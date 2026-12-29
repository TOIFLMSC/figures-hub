from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image

import albums
import forum
import nsfw_policy
import nsfw_shadow
import pending_family_resolution as pending
import storage as s
from domain import Item,Settings,digest,now


class PendingFamilyTests(TestCase):
    def setUp(self):
        self.folder=Path(self.enterContext(TemporaryDirectory()));self.database=self.folder/'personal.sqlite'
        s.setup(self.database)
        self.source='https://t.me/example_shop/42'
        buffer=BytesIO();Image.new('RGB',(40,60),'green').save(buffer,format='PNG')
        self.photo=albums.cache(self.folder,buffer.getvalue())
        with s.db(self.database) as c:
            self.interest=dict(Settings(query='NSFW',kind='NSFW',notify=True).model_dump(),revision='test',nsfw_confirmed_only=True)
            self.interest['id']=s.save(c,'interests',self.interest)
            for version,price in (('Standard Version',1000),('Deluxe Version',2000)):
                item=Item(name='Hero - '+version,character='Hero',franchise='Story',maker='Example Studio',variant=version,
                          url=self.source,vendor='Example',price=price,status='preorder',date=now()[:10],source_fingerprint='caption',
                          scale='1/6',nsfw=False,nsfw_status='review',photo_scope='shared',
                          gallery_urls=['https://shop.example/image.png'],gallery_cache={'https://shop.example/image.png':self.photo}).model_dump()
                nsfw_policy.remember_review(c,item)
            reviews=s.rows(c,nsfw_policy.REVIEW_KIND)
            self.assertEqual(len(reviews),2)
            items=list({nsfw_policy.identity(item):item for item in nsfw_shadow.source_items(c)[self.source]}.values())
            signatures=sorted(nsfw_policy.model_signature(c,item) for item in items)
            text=nsfw_shadow.classifier_text(items);keys=sorted(nsfw_policy.identity(item) for item in items)
            self.case=dict(id='PF-'+digest(self.source,*keys),scope='pending-source-family',member_keys=keys,
                           source_urls=[self.source],review_ids=sorted(row['id'] for row in reviews),variants=2,
                           files=[self.photo],evidence=digest(*signatures),media=digest(self.photo),input=digest(*signatures,self.photo),
                           text_input='text:'+sha256(text.encode('utf-8')).hexdigest(),text=text,
                           title='Hero',characters=['hero'],shops=['shop'],channels=['example_shop'])

    def test_scale_reprint_needs_exact_run_and_terms(self):
        base=dict(maker='Studio',name='Hero',franchise='Story',character='Hero',url=self.source,
                  source_fingerprint='fp',shop_id=2,source_photo_count=6,date='2026-01-01',
                  currency='RUB',price=300,status='preorder',deposit=100)
        old=[dict(base,scale=scale,height_cm=height,variant=f'Версия {scale}, {height} см',
                  tags=['Тираж 198 экземпляров']) for scale,height in [('1/4',43),('1/6',30)]]
        new=[dict(d,variant=d['variant'][7:]+', тираж 198 экземпляров') for d in old]
        self.assertTrue(pending.scale_reprints(old,new[::-1]))
        for change in (dict(deposit=110),dict(variant='1/4, 43 см, тираж 128 экземпляров'),
                       dict(source_fingerprint='edited'),dict(variant='1/4, 43 см, DLC')):
            self.assertFalse(pending.scale_reprints(old,[dict(new[0],**change),new[1]]))

    def test_partial_source_restores_only_missing_offer_after_full_review(self):
        import family_category
        with s.db(self.database) as c:
            rows=s.rows(c,nsfw_policy.REVIEW_KIND)
            shop=s.save(c,'shops',dict(name='Example',sources=[dict(url='https://t.me/example_shop',role='Каталог')]))
            for row in rows:
                row['item'].update(source_url='https://t.me/example_shop',source_photo_count=1)
                row['items']=[row['item']]
                s.save(c,nsfw_policy.REVIEW_KIND,row)
            first=Item.model_validate(dict(rows[0]['item'],shop_id=shop)).normalized()
            s.store_item(c,first);albums.attach(c,first['lot'],[self.photo])
            c.execute("DELETE FROM records WHERE kind=? AND id=?",(nsfw_policy.REVIEW_KIND,rows[0]['id']))
            family=c.execute('SELECT family FROM family_members WHERE edition=?',(first['key'],)).fetchone()[0]
            proof,_,_=pending.existing_evidence(c,self.folder,family)
            self.assertTrue(proof['partial_source'])
            case=dict(proof,scope='existing-family',title='Hero')
            with self.assertRaises(ValueError):
                pending.materialize(c,self.folder,dict(case,variants=1),dict(decision='adult'))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
            pending.materialize(c,self.folder,case,dict(decision='adult'))
            confirmed=family_category.confirmed_owner(c,family)
            self.assertEqual(confirmed['category'],'adult')
            self.assertEqual(len(confirmed['catalog_snapshot']),2)
            self.assertEqual(len({v['variant'] for v in confirmed['catalog_snapshot']}),2)
            self.assertEqual(nsfw_policy.pending(c)['total'],0)

    def test_paid_adult_version_requires_same_option_and_article(self):
        import family_category
        first=dict(lot='one',url='https://t.me/example_shop/1',price=2000,currency='RUB',
                   shop_id=5,variant='Версия 18+',evidence='Артикул 12345',nsfw=True,nsfw_status='adult')
        second=dict(first,lot='two',url='https://vk.ru/wall-123_1',nsfw=False,nsfw_status='review')
        def check(item,variant='a'):
            return family_category.explicit_seller_version([(first,dict(variant='a')),(item,dict(variant=variant))])
        self.assertEqual(check(second),{'one'})
        self.assertFalse(check(second,'b'))
        for fields in (dict(price=1000),dict(evidence='Артикул 12346'),dict(variant='Стандартная версия'),
                       dict(url=first['url']),dict(shop_id=6)):
            self.assertFalse(check(dict(second,**fields)))

    def test_existing_family_uses_whole_gallery_without_recreating_offers(self):
        import family_category
        with s.db(self.database) as c:
            original=pending.materialize(c,self.folder,self.case,dict(decision='adult'))
            family=original['family']
            c.execute('DELETE FROM metadata WHERE key=?',('family-category-owner:'+family,))
            for rid in self.case['review_ids']:
                review=s.get(c,nsfw_policy.REVIEW_KIND,rid)
                s.save(c,nsfw_policy.REVIEW_KIND,dict(review,state='pending'))
            before=list(c.execute('SELECT lot,edition,value FROM listings ORDER BY lot'))
            proof,_,_=pending.existing_evidence(c,self.folder,family)
            case=dict(proof,scope='existing-family',title='Hero',characters=['hero'],shops=['shop'],channels=['example_shop'])
            with self.assertRaises(ValueError):
                pending.materialize(c,self.folder,dict(case,review_ids=case['review_ids'][:1]),dict(decision='excluded'))
            with self.assertRaises(ValueError):
                pending.materialize(c,self.folder,dict(case,files=[]),dict(decision='excluded'))
            with self.assertRaises(ValueError):
                pending.materialize(c,self.folder,dict(case,offer_terms={}),dict(decision='excluded'))
            pending.materialize(c,self.folder,case,dict(decision='excluded'))
            self.assertEqual(family_category.confirmed_owner(c,family)['category'],'excluded')
            self.assertEqual(before,list(c.execute('SELECT lot,edition,value FROM listings ORDER BY lot')))
            self.assertEqual([row['id'] for row in pending.training_rows(c)],['F-'+family])
            self.assertEqual(nsfw_policy.pending(c)['total'],0)

    def test_repeated_advertisements_keep_four_prices_in_two_options(self):
        with s.db(self.database) as c:
            base=s.rows(c,nsfw_policy.REVIEW_KIND)[0]['item']
        fresh=self.folder/'repeat.sqlite'
        s.setup(fresh)
        with s.db(fresh) as c:
            second='https://t.me/example_shop/43'
            buffer=BytesIO()
            Image.new('RGB',(40,60),'blue').save(buffer,format='PNG')
            files=[self.photo,albums.cache(self.folder,buffer.getvalue())]
            urls=['https://shop.example/image.png','https://shop.example/second.png']
            for url,price,deluxe in (
                (self.source,1000,'Делюкс версия с акриловым магнитом и гобеленом 40 × 28 см'),
                (second,900,'Deluxe: фигурка, акриловый магнит и гобелен 40 × 28 см'),
            ):
                for label,amount in (('Standard Version',price),(deluxe,price+1000)):
                    title=label if label!=deluxe else ('Делюкс версия' if url==self.source else 'Deluxe')
                    offer=dict(base,url=url,shop_id=7,height_cm=25,evidence='Артикул 12345',model_family='Hero',
                               name='Hero - '+title,variant=label,price=amount,source_fingerprint=url,
                               gallery_urls=urls,gallery_cache=dict(zip(urls,files)))
                    nsfw_policy.remember_review(c,Item.model_validate(offer).normalized())
            reviews=s.rows(c,nsfw_policy.REVIEW_KIND)
            by_url=nsfw_shadow.source_items(c)
            items=[item for url in (self.source,second) for item in by_url[url]]
            keys=sorted({nsfw_policy.identity(item) for item in items})
            signatures=sorted(nsfw_policy.model_signature(c,item) for item in items)
            text=nsfw_shadow.classifier_text(items)
            files.sort()
            case=dict(self.case,id='PF-'+digest(self.source,second,*keys),source_urls=[self.source,second],
                      review_ids=sorted(row['id'] for row in reviews),member_keys=keys,
                      files=files,evidence=digest(*signatures),media=digest(*files),input=digest(*signatures,*files),
                      text_input='text:'+sha256(text.encode('utf-8')).hexdigest(),text=text)
            result=pending.materialize(c,self.folder,case,dict(decision='adult'))
            self.assertEqual(len(result['lots']),4)
            variants={}
            for row in c.execute('''SELECT m.variant,l.value,a.files FROM family_members m
                    JOIN listings l ON m.edition=l.edition JOIN albums a ON l.lot=a.lot WHERE m.family=?''',
                    (result['family'],)):
                variants.setdefault(row[0],set()).add(json.loads(row[1])['price'])
                self.assertEqual(set(json.loads(row[2])),set(files))
            self.assertCountEqual(variants.values(),[{900,1000},{1900,2000}])
            self.assertEqual(len(pending.training_rows(c)),1)

    def test_full_gallery_keeps_two_sellers_and_two_paid_scales(self):
        import verified_source_family_link as links
        from unittest.mock import patch
        second='https://t.me/other_shop/43'
        with s.db(self.database) as c:
            base=s.rows(c,nsfw_policy.REVIEW_KIND)[0]['item']
            c.execute('DELETE FROM records WHERE kind=?',(nsfw_policy.REVIEW_KIND,))
            old=[];new=[]
            for url,offers,shop,currency in ((self.source,old,'Example','RUB'),(second,new,'Other','CNY')):
                source=url.rsplit('/',1)[0]
                shop_id=s.save(c,'shops',dict(name=shop,sources=[dict(url=source,role='Каталог')]))
                for scale,height,amount in (('1/4',31,2000),('1/6',21,1000)):
                    label='Масштаб '+scale if offers is old else f'{scale}, {height} см'
                    offer=Item.model_validate(dict(base,source_url=source,url=url,shop_id=shop_id,
                        vendor=shop,price=amount if offers is old else amount/10,currency=currency,
                        name='Hero '+scale,variant=label,source_fingerprint=url,source_photo_count=1,
                        scale=scale,height_cm=height,model_family='Hero')).normalized()
                    offers.append(offer)
                    if offers is old:
                        s.store_item(c,offer)
                        albums.attach(c,offer['lot'],[self.photo])
                    else:
                        nsfw_policy.remember_review(c,offer)
            family=c.execute('SELECT family FROM family_members WHERE edition=?',(old[0]['key'],)).fetchone()[0]
            new=nsfw_shadow.source_items(c)[second]
            keys=sorted(nsfw_policy.identity(d) for d in new)
            files={second:[self.photo]}
            _,terms=pending.offer_evidence(c,new,files)
            signatures=sorted(nsfw_policy.model_signature(c,d) for d in new)
            text=nsfw_shadow.classifier_text(new)
            case=dict(self.case,id='PF-'+digest(second,*keys),source_urls=[second],member_keys=keys,
                      review_ids=sorted(r['id'] for r in s.rows(c,nsfw_policy.REVIEW_KIND)),
                      evidence=digest(*signatures),input=digest(*signatures,self.photo),
                      text_input='text:'+sha256(text.encode()).hexdigest(),**terms)
            verified=pending.verify(c,self.folder,case)
            self.assertIsNone(links.gallery_match(c,self.folder,case,dict(verified,items=new[:1]),family))
            with patch('verified_source_family_link.gallery_equivalent',return_value=False):
                self.assertIsNone(links.gallery_match(c,self.folder,case,verified,family))
            with self.assertRaises(ValueError):
                pending.verify(c,self.folder,dict(case,offer_terms={}))
            links.link(c,self.folder,case,full_family=family)
            proof,items,_=pending.existing_evidence(c,self.folder,family)
            self.assertEqual(proof['variants'],2)
            self.assertEqual(len(proof['source_urls']),2)
            self.assertEqual(len(items),4)
            self.assertCountEqual([(d['currency'],d['price']) for d in items],
                                  [('RUB',2000),('RUB',1000),('CNY',200),('CNY',100)])
            self.assertEqual(proof['files'],[self.photo])
            self.assertFalse(s.meta(c,'family-category-owner:'+family))
            pending.materialize(c,self.folder,dict(proof,scope='existing-family',title='Hero',
                characters=['hero'],shops=['Example','Other'],channels=['example_shop','other_shop']),dict(decision='excluded'))
            self.assertEqual(len(pending.family_category.confirmed_owner(c,family)['catalog_snapshot']),4)

    def test_repeat_option_matching_requires_complete_equivalent_offers(self):
        other='https://t.me/example_shop/43'
        files={self.source:['a','b'],other:['b','a']}
        base=dict(shop_id=7,scale='1/6',height_cm=25,evidence='Артикул 12345',price=1000)
        offers=[dict(base,url=url,variant=variant,key=key) for url,variant,key in (
            (self.source,'Standard Version','s'),(other,'Standard Version','s'),
            (self.source,'Deluxe: фигурка, акриловый магнит','a'),(other,'Делюкс версия с акриловым магнитом','b'))]
        self.assertEqual(pending.repeated_options(offers,files),[['a','b'],['s']])
        self.assertEqual(pending.repeat_option_label(dict(variant='Deluxe — фигурка, акриловый магнит и гобелен с артом 40 × 28 см')),
                         pending.repeat_option_label(dict(variant='Делюкс версия с акриловым магнитом и гобеленом 40 × 28 см')))
        for change in (dict(evidence='Артикул 12346'),dict(variant='Deluxe: фигурка, гобелен'),
                       dict(height_cm=30),dict(shop_id=8)):
            self.assertEqual(pending.repeated_options([*offers[:-1],dict(offers[-1],**change)],files),[])
        self.assertEqual(pending.repeated_options(offers,{**files,other:['a','c']}),[])
        colors=[*offers[:2],dict(offers[2],variant='Deluxe Version (Red)'),
                dict(offers[3],variant='Deluxe Version (Blue)')]
        self.assertEqual(pending.repeated_options(colors,files),[])
        for left,right in (('12345-A','12345-B'),('12345.01','12345.02'),('12345/1','12345/2')):
            skus=[dict(offer,evidence='Артикул '+(left if offer['url']==self.source else right)) for offer in offers]
            self.assertEqual(pending.repeated_options(skus,files),[])
        for left,right in (('Deluxe Version (Red)','Deluxe Version (Blue)'),('Deluxe Red','Deluxe Blue')):
            titles=[*offers[:2],dict(offers[2],variant='Deluxe Version',name=left),
                    dict(offers[3],variant='Deluxe Version',name=right)]
            self.assertEqual(pending.repeated_options(titles,files),[])
        vk='https://vk.ru/wall-11_42'
        vk_offers=[dict(offer,url=vk) if offer['url']==other else offer for offer in offers]
        self.assertEqual(pending.repeated_options(vk_offers,{self.source:files[self.source],vk:files[other]}),
                         [['a','b'],['s']])

    def test_cross_channel_scales_require_a_complete_matching_publication(self):
        from unittest.mock import patch
        vk='https://vk.ru/wall-11_42'
        shops=[dict(id=7,sources=[dict(url='https://t.me/example_shop',role='Каталог'),
                                   dict(url='https://vk.ru/club11',role='Каталог')])]
        files={self.source:['a','b','c','d','e'],vk:['f','g','h','i','j']}
        base=dict(shop_id=7,character='Hero',franchise='Story',maker='Studio',model_family='Hero',
                  status='preorder',date='2026-12-26',expected_by='2027-09-30',currency='RUB',
                  source_photo_count=5,nsfw_status='review')
        offers=[dict(base,url=url,source_fingerprint=revision,evidence=text,scale=scale,height_cm=height,
                     name='Hero '+scale,variant='Масштаб '+scale,price=price,deposit=price/2,key=scale)
                for url,revision,text in ((self.source,'one','По артикулу 12345'),(vk,'two','Артикул 12345'))
                for scale,height,price in (('1/6',25,1000),('1/4',37,2000))]
        def match(items):
            return pending.repeated_options(items,files,folder=self.folder,shops=shops)
        with patch('albums.usable',return_value=True), \
             patch('verified_source_family_link.gallery_equivalent',return_value=True) as gallery, \
             patch('albums.stored_fingerprint',return_value=None):
            self.assertCountEqual(match(offers[::-1]),[['1/6'],['1/4']])
            for change in (dict(evidence='Артикул 12345-A'),dict(evidence='Артикул 12345.01'),
                           dict(evidence='Артикул 12345 / 2'),dict(tags=['SKU 12345.02']),
                           dict(evidence='Артикул 12346'),dict(variant='Масштаб 1/4 Deluxe'),
                           dict(price=900),dict(deposit=99),dict(height_cm=38),dict(shop_id=8),
                           dict(source_fingerprint='different'),dict(source_photo_count=6),
                           dict(name='Hero 1/4 Red'),dict(source_superseded=True),dict(fee=20),
                           dict(shipping=30),dict(rate=2),dict(total_range=[100,200]),
                           dict(evidence='Артикул 12345, доставка из Китая')):
                self.assertFalse(match([*offers[:-1],dict(offers[-1],**change)]),change)
            self.assertFalse(match(offers[:-1]))
            gallery.return_value=False
            self.assertFalse(match(offers))

    def test_same_article_repost_keeps_original_review_until_full_offer_is_verified(self):
        import family_category
        with s.db(self.database) as c:
            s.save(c,'shops',dict(name='Example',sources=[dict(url='https://t.me/example_shop',role='Каталог')]))
            originals=s.rows(c,nsfw_policy.REVIEW_KIND)
            for row in originals:
                row['item'].update(source_url='https://t.me/example_shop',evidence='Артикул 12345',date='2026-01-01')
                row['items']=[row['item']]
                s.save(c,nsfw_policy.REVIEW_KIND,row)
            items=[row['item'] for row in originals]
            signatures=sorted(nsfw_policy.model_signature(c,d) for d in items)
            text=nsfw_shadow.classifier_text(items)
            case=dict(self.case,evidence=digest(*signatures),input=digest(*signatures,self.photo),
                      text=text,text_input='text:'+sha256(text.encode('utf-8')).hexdigest())
            result=pending.materialize(c,self.folder,case,dict(decision='adult'))
            for item in items:
                repeat=dict(item,url='https://t.me/example_shop/43',date='',source_fingerprint='new',price=900)
                post=dict(url=repeat['url'],date='2026-03-01',source='https://t.me/example_shop',text='New offer')
                nsfw_policy.remember_review(c,repeat,post)
                nsfw_policy.remember_review(c,repeat,post)
            self.assertEqual(family_category.confirmed_owner(c,result['family'])['category'],'adult')
            self.assertEqual(nsfw_policy.pending(c)['total'],2)
            self.assertEqual(len(pending.training_rows(c)),1)
            for row in s.rows(c,nsfw_policy.REVIEW_KIND):
                self.assertEqual(len(row['items']),1)

    def test_repeat_offer_reuses_only_confirmed_options_with_distinct_shared_frames(self):
        from unittest.mock import patch
        import verified_source_family_link as linker
        import family_category
        import families
        base=dict(shop_id=7,source_url='https://t.me/example_shop',maker='Studio',character='Hero',
                  model_family='Hero',franchise='Story',scale='1/6',height_cm=25,price=1000,currency='RUB',
                  date='2026-02-01',expected_by='2026-12-31',evidence='Артикул 12345',status='preorder',
                  photo_scope='shared',source_fingerprint='old',source_photo_count=5,vendor='Shop',url=self.source)
        old=[dict(base,variant=v,key=v,name='Hero - '+v) for v in ('Standard Version','Deluxe Version')]
        new=[dict(d,url='https://t.me/example_shop/43',date='2026-03-01',source_fingerprint='new',price=900) for d in old]
        files=['a','b','c','d','e']
        entries=[dict(edition=str(i),variant=str(i),item=d,files=files) for i,d in enumerate(old)]
        with s.db(self.database) as c:
            c.execute('INSERT INTO family_aliases(signature,family) VALUES(?,?)',(families.descriptor(old[0])[0],'f'))
            with patch.object(family_category,'confirmed_owner',return_value=dict(category='adult',source='pending-family-review',original_review=dict(files=files))), \
                 patch.object(linker,'_source_owner',return_value=7),patch.object(linker,'_complete_gallery',return_value=True), \
                 patch.object(albums,'stored_fingerprint',return_value=None):
                def match(items,images=files[:4]+['z']):
                    return linker.repeat_match(c,self.folder,items,images,{'f':entries},[])
                result=match(new)
                self.assertEqual([e['mapped']['key'] for e in result['entries']],['0','1'])
                self.assertFalse(match(new,files[:3]+['z','q']))
                for change in (dict(variant='Deluxe Red'),dict(variant='Deluxe Edition (poster)'),
                               dict(name='Hero Deluxe Version with poster'),dict(evidence='Артикул 12345-A'),dict(height_cm=30),
                               dict(shop_id=8),dict(date=base['date']),dict(expected_by='2027-01-31')):
                    self.assertIsNone(match([new[0],dict(new[1],**change)]),change)

    def test_confirmed_family_keeps_offers_and_category_without_individual_training_labels(self):
        with s.db(self.database) as c:
            pending.verify(c,self.folder,self.case)
            result=pending.materialize(c,self.folder,self.case,dict(decision='adult',note='Checked gallery'))
            self.assertEqual(len(result['lots']),2)
            self.assertEqual(len(s.library(c)),2)
            self.assertTrue(all(not group['archived'] for group in s.library(c)))
            self.assertTrue(all(group['offers'][0]['family_nsfw_status']=='adult' for group in s.library(c)))
            offers=forum.inventory(c)[1][('general:'+str(self.interest['id']),result['family'])]
            self.assertEqual({entry['d']['price'] for entry in offers},{1000,2000})
            self.assertEqual(len({entry['m']['variant'] for entry in offers}),2)
            self.assertTrue(all(entry['d']['nsfw_status']=='review' and not entry['d']['nsfw'] for entry in offers))
            self.assertEqual(nsfw_policy.pending(c)['total'],0)
            self.assertTrue(all(row['state']=='family-resolved' for row in s.rows(c,nsfw_policy.REVIEW_KIND)))
            import duplicate_review_queue as queue
            case=dict(id='category-card',kind='nsfw',review_id=self.case['review_ids'][0])
            self.assertIn(case['id'],queue.archived_cases(c,[case]))
            self.assertEqual(s.rows(c,nsfw_policy.REVIEW_KIND)[0]['family_category'],result['family'])
            training=pending.training_rows(c)
            self.assertEqual([(row['owner_category'],row['owner_comment']) for row in training],[('adult','Checked gallery')])
            owner_key='family-category-owner:'+result['family']
            owner=s.meta(c,owner_key)
            for field in ('characters','shops','channels'):
                owner['original_review'].pop(field)
            s.remember(c,owner_key,owner)
            restored=pending.training_rows(c)[0]
            self.assertEqual(restored['characters'],['hero'])
            self.assertEqual(restored['channels'],['t.me/example_shop'])
            self.assertEqual(restored['shops'],['example'])
            self.assertEqual(restored['files'],training[0]['files'])
            self.assertEqual(restored['text_input'],training[0]['text_input'])
            self.assertEqual(pending.materialize(c,self.folder,self.case,dict(decision='adult')),result)
            row=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.remember_review(c,row['item'])
            self.assertEqual(nsfw_policy.pending(c)['total'],0)
            nsfw_policy.remember_review(c,dict(row['item'],source_fingerprint='changed'))
            self.assertEqual(nsfw_policy.pending(c)['total'],1)
            self.assertEqual(pending.training_rows(c),[])
            self.assertNotIn(('general:'+str(self.interest['id']),result['family']),forum.inventory(c)[1])

    def test_reviewed_gallery_requires_all_frames_of_shorter_album(self):
        import verified_source_family_link as linker
        from unittest.mock import patch
        with patch.object(albums,'stored_fingerprint',return_value=None):
            files=['one','two','three','four','five']
            self.assertTrue(linker.reviewed_gallery_match(self.folder,files+['extra'],files))
            self.assertFalse(linker.reviewed_gallery_match(self.folder,files,files[:4]+['other','extra']))
            self.assertFalse(linker.reviewed_gallery_match(self.folder,files[:4],files))
            self.assertFalse(linker.reviewed_gallery_match(self.folder,files,files+['a','b']))
        self.assertEqual(linker.option_identity(dict(variant='1/4',scale='1/4')),linker.option_identity(dict(variant='Масштаб 1/4',scale='1/4')))
        self.assertEqual(linker.option_identity(dict(variant='Обычная версия')),'standard')
        self.assertNotEqual(linker.option_identity(dict(variant='Deluxe со сменным лицом с закрытыми глазами')),'standard')

    def test_shop_option_keeps_accessories_and_only_trims_matching_franchise(self):
        import verified_source_family_link as linker
        a=dict(variant='Максимальная — 2 сменные головы, клетка',model_family='Hero',franchise='Story')
        b=dict(a,variant='Максимальная версия: статуя, 2 сменные головы, клетка',model_family='Hero — Story')
        self.assertEqual(linker._seller_option(a),linker._seller_option(b))
        self.assertEqual(linker._seller_title(a),linker._seller_title(b))
        self.assertNotEqual(linker._seller_option(a),linker._seller_option(dict(b,variant='Максимальная — 2 сменные головы')))
        self.assertNotEqual(linker._seller_title(a),linker._seller_title(dict(b,model_family='Hero — Other')))
        self.assertEqual(linker._seller_option(dict(variant='Стандартная версия A')),
                         linker._seller_option(dict(variant='Standard Version A')))
        self.assertNotEqual(linker._seller_option(dict(variant='Максимальная версия A+')),
                            linker._seller_option(dict(variant='Максимальная версия A')))
        self.assertNotEqual(linker._seller_option(dict(variant='Максимальная версия B с накидкой')),
                            linker._seller_option(dict(variant='Максимальная версия B с подставкой')))

    def test_parallel_options_keep_single_characters_and_dlc_separate(self):
        import model_family_link as link
        files=[]
        for i in range(5):
            buffer=BytesIO()
            Image.new('RGB',(40,60),(i*50,20,150)).save(buffer,format='PNG')
            files.append(albums.cache(self.folder,buffer.getvalue()))
        sources=('https://t.me/shop/1','https://vk.ru/wall-1_2')
        offers=[]
        for url in sources:
            for subject in ('Alpha','Beta','Alpha & Beta'):
                for dlc in (False,True):
                    suffix='набор из двух версий' if '&' in subject else 'обычная версия'
                    if dlc:suffix='набор из двух версий с DLC 18+' if '&' in subject else 'DLC 18+'
                    name=subject+' 1/6 — '+suffix
                    offers.append(Item(name=name,variant=suffix,character=subject,
                                       url=url,source_fingerprint=digest(url),maker='Studio X',franchise='Story',
                                       scale='1/6',date='2026-01-02',shop_id=1,price=1000+len(offers)%6,
                                       source_photo_count=5,currency='RUB',status='preorder').normalized())
        galleries={url:files for url in sources}
        shops=[dict(id=1,sources=[dict(url=url,role='Каталог') for url in sources])]
        groups=link.pending_partition(self.folder,offers,galleries,shops=shops)
        self.assertEqual(len(groups),6)
        self.assertEqual({frozenset(group) for group in groups},
                         {frozenset((a['key'],b['key'])) for a,b in zip(offers[:6],offers[6:])})
        for field,value in (('price',990),('name','Alpha 1/6 — версия с DLC 18+ и подставкой'),
                            ('source_fingerprint','other'),('shop_id',2),('variant','DLC 18+'),
                            ('condition','used'),('character','Beta'),('name','Alpha 1/5 — обычная версия'),
                            ('expected_by','2027-01-01'),('status','stock')):
            self.assertFalse(link.pending_partition(self.folder,[dict(offers[0],**{field:value}),*offers[1:]],galleries,shops=shops))
        self.assertFalse(link.pending_partition(self.folder,offers,{sources[0]:files[:4],sources[1]:files},shops=shops))
        self.assertFalse(link.pending_partition(self.folder,offers,galleries,shops=[]))
        from nightly_family_forecasts import model_components
        pending_sources={url:dict(items=[d for d in offers if d['url']==url],files=files,reviews={url}) for url in sources}
        self.assertEqual(list(model_components(self.folder,pending_sources,shops)),[(sorted(sources),6)])
        self.assertNotEqual(link.option(dict(variant='B — Underwear')),link.option(dict(variant='A — Black Suit')))
        self.assertEqual(link.option(dict(variant='C — комплект версий A+B')),link.option(dict(variant='Комплект обеих версий')))

    def test_coded_options_preserve_hair_and_bundle_contents(self):
        import verified_source_family_link as linker
        code=lambda label:linker.coded_option(dict(variant=label))
        self.assertEqual(code('B, White Hair'),code('B — белые волосы'))
        self.assertNotEqual(code('B, Black Hair'),code('B — белые волосы'))
        self.assertEqual(code('C, комплект A+B'),code('C — две полноценные фигуры A и B'))
        self.assertFalse(code('C, комплект A+D'))
        self.assertFalse(code('B, другая подставка'))
        self.assertEqual(linker.scale_option(dict(variant='Масштаб 1/4',scale='1/4')),'1/4')
        self.assertFalse(linker.scale_option(dict(variant='Масштаб 1/4',scale='1/6')))
        self.assertEqual(linker.scale_option(dict(variant='1/4, 40 см',scale='1/4',height_cm=40)),'1/4')
        self.assertEqual(linker.scale_option(dict(variant='Версия высотой 40 см',scale='1/4',height_cm=40)),'1/4')
        self.assertFalse(linker.scale_option(dict(variant='1/4, 40 см',scale='1/4',height_cm=30)))
        self.assertFalse(linker.scale_option(dict(variant='Версия высотой 40 см, Deluxe',scale='1/4',height_cm=40)))

    def test_verified_cross_source_link_keeps_each_existing_variant(self):
        import families,identity_merge,verified_source_family_link as linker
        with s.db(self.database) as c:
            shop=s.save(c,'shops',dict(name='Example',sources=[dict(url='https://t.me/example_shop',role='Каталог'),dict(url='https://vk.ru/example_shop',role='Каталог')]))
            keys=[]
            for row in s.rows(c,nsfw_policy.REVIEW_KIND):
                item=Item.model_validate(dict(row['item'],url='https://vk.ru/wall-111_42',source_url='https://vk.ru/example_shop',source_fingerprint='vk-caption',nsfw=False,nsfw_status='',shop_id=shop)).normalized()
                s.store_item(c,item);albums.attach(c,item['lot'],[self.photo]);keys.append(item['key'])
            members=[families.membership(c,key) for key in keys]
            if len({m['family'] for m in members})>1:identity_merge.merge(c,set(keys),preserve_variants=True,owner_confirmed=True)
            s.remember(c,'owner-separated-source-family:'+self.case['id'],dict(input=self.case['input']))
            with self.assertRaisesRegex(ValueError,'отдельную модель'):
                linker.link(c,self.folder,self.case)
            c.execute('DELETE FROM metadata WHERE key=?',('owner-separated-source-family:'+self.case['id'],))
            result=linker.link(c,self.folder,self.case)
            self.assertEqual({row['edition'] for row in result['mapping']},set(keys))
            self.assertEqual(c.execute('SELECT count(*) FROM editions').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],4)
            self.assertEqual(nsfw_policy.pending(c)['total'],2)
            self.assertEqual(pending.training_rows(c),[])
            self.assertEqual(linker.link(c,self.folder,self.case),result)
            self.assertNotIn(('general:'+str(self.interest['id']),result['family']),forum.inventory(c)[1])
            answer=dict(decision='excluded',note='Checked on both platforms')
            applied=pending.materialize(c,self.folder,self.case,answer)
            self.assertEqual(applied['family'],result['family'])
            self.assertEqual(nsfw_policy.pending(c)['total'],0)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],4)
            self.assertEqual([row['owner_comment'] for row in pending.training_rows(c)],[answer['note']])
            self.assertEqual(pending.materialize(c,self.folder,self.case,answer),applied)
            with self.assertRaises(ValueError):
                pending.materialize(c,self.folder,self.case,dict(decision='adult'))
            with self.assertRaises(ValueError):
                linker.link(c,self.folder,self.case,category='adult',answer=dict(decision='adult'))

    def test_owner_separates_new_model_despite_shared_family_alias(self):
        import family_category, families, identity_merge
        with s.db(self.database) as c:
            items=pending.verify(c,self.folder,self.case)['items']
            source='https://t.me/example_shop/45'
            old=Item.model_validate(dict(items[0],url=source,name='Hero - Exclusive Version',
                                        variant='Exclusive Version',source_fingerprint='other')).normalized()
            s.store_item(c,old)
            albums.attach(c,old['lot'],[self.photo])
            other=families.membership(c,old['key'])['family']
            s.remember(c,'owner-separated-source-family:'+self.case['id'],
                       dict(input=self.case['input'],keys=sorted(Item.model_validate(item).normalized()['key'] for item in items),
                            other_family=other,other_input=family_category.catalog_evidence(c,other)['input']))
            linked=pending.materialize(c,self.folder,self.case,dict(decision='excluded'))
            self.assertNotEqual(linked['family'],other)
            keys=[r[0] for r in c.execute('SELECT edition FROM family_members')]
            with self.assertRaisesRegex(ValueError,'разные модели'):
                identity_merge.merge(c,keys,preserve_variants=True,owner_confirmed=True)
            with self.assertRaisesRegex(ValueError,'разные модели'):
                families.move(c,old['key'],linked['family'],whole_family=True)

    def test_changed_review_is_rejected_before_changing_catalogue(self):
        with s.db(self.database) as c:
            row=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.remember_review(c,dict(row['item'],source_fingerprint='changed'))
            with self.assertRaises(ValueError):pending.materialize(c,self.folder,self.case,dict(decision='adult'))
            self.assertEqual(s.library(c),[])
            self.assertEqual(nsfw_policy.pending(c)['total'],2)

    def test_excluded_family_stays_out_of_confirmed_category(self):
        with s.db(self.database) as c:
            result=pending.materialize(c,self.folder,self.case,dict(decision='excluded'))
            self.assertEqual(nsfw_policy.pending(c)['total'],0)
            self.assertTrue(all(group['archived'] for group in s.library(c)))
            self.assertNotIn(('general:'+str(self.interest['id']),result['family']),forum.inventory(c)[1])
            nsfw_policy.remember_review(c,s.rows(c,nsfw_policy.REVIEW_KIND)[0]['item'])
            self.assertEqual(nsfw_policy.pending(c)['total'],0)

    def test_incomplete_original_gallery_prevents_automatic_family(self):
        with s.db(self.database) as c:
            for row in s.rows(c,nsfw_policy.REVIEW_KIND):
                row['item']['source_photo_count']=6
                row['items']=[row['item']]
                s.save(c,nsfw_policy.REVIEW_KIND,row)
            with self.assertRaisesRegex(ValueError,'полная исходная'):
                pending.verify(c,self.folder,self.case,automatic=True)

    def test_approved_batch_does_not_create_owner_training_label(self):
        with s.db(self.database) as c:
            with self.assertRaises(ValueError):pending.materialize(c,self.folder,self.case,dict(decision='adult'),model_batch='fixture')
            s.remember(c,'pending-family-batch-approved:fixture',dict(cases={self.case['id']:dict(input=self.case['input'],decision='adult')}))
            result=pending.materialize(c,self.folder,self.case,dict(decision='adult'),model_batch='fixture')
            self.assertEqual(result['source'],'pending-family-batch')
            self.assertIn(('general:'+str(self.interest['id']),result['family']),forum.inventory(c)[1])
            self.assertEqual(pending.training_rows(c),[])

    def test_changed_gallery_or_concrete_guard_reopens_family(self):
        with s.db(self.database) as c:
            result=pending.materialize(c,self.folder,self.case,dict(decision='adult'))
            row=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.remember_review(c,dict(row['item'],nsfw=False,nsfw_status='',gallery_urls=['https://shop.example/new.png']))
            self.assertEqual(nsfw_policy.pending(c)['total'],1)
            self.assertNotIn(('general:'+str(self.interest['id']),result['family']),forum.inventory(c)[1])
            with self.assertRaises(ValueError):pending.materialize(c,self.folder,self.case,dict(decision='adult'))

    def test_mixed_ordinary_review_preserves_veto_and_never_enters_training(self):
        import family_category
        with s.db(self.database) as c:
            result=pending.materialize(c,self.folder,self.case,dict(decision='excluded'))
            family=result['family']
            key='family-category-owner:'+family
            item=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(result['lots'][0],)).fetchone()[0])
            item.update(nsfw=False,nsfw_status='excluded',nsfw_reason='underage')
            identity=nsfw_policy.identity(item)
            s.remember(c,'nsfw:veto:'+identity,'underage')
            c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(item),item['lot']))
            c.execute('DELETE FROM metadata WHERE key=?',(key,))
            pending.record_family_decision(c,dict(self.case,id='voice-review'),
                    dict(decision='excluded',ordinary_only=True),'pending-family-review',
                    dict(reviews=s.rows(c,nsfw_policy.REVIEW_KIND)),family,result['lots'])
            rows=family_category._current(c,family)
            owner=s.meta(c,key)
            self.assertEqual(family_category.confirmed_owner(c,family)['category'],'excluded')
            self.assertEqual(pending.training_rows(c),[])
            self.assertEqual(s.meta(c,'nsfw:veto:'+identity),'underage')
            self.assertFalse(family_category._matches_evidence(c,dict(owner,category='adult'),rows))
            source_key='shared-gallery-owner:'+digest(item['url'])
            s.remember(c,source_key,dict(category='adult'))
            self.assertFalse(family_category.confirmed_owner(c,family))
            c.execute('DELETE FROM metadata WHERE key=?',(source_key,))
            self.assertTrue(family_category.confirmed_owner(c,family))
            s.remember(c,'nsfw:conflict:'+identity,True)
            self.assertFalse(family_category.confirmed_owner(c,family))

    def test_ordinary_review_preserves_original_source_guard_without_relabelling_listing(self):
        import family_category
        with s.db(self.database) as c:
            result=pending.materialize(c,self.folder,self.case,dict(decision='excluded'))
            family=result['family']
            rows=s.rows(c,nsfw_policy.REVIEW_KIND)
            row=rows[0]
            row['item'].update(nsfw_status='excluded',nsfw_reason='underage')
            row['items']=[row['item']]
            s.save(c,nsfw_policy.REVIEW_KIND,row)
            key='family-category-owner:'+family
            c.execute('DELETE FROM metadata WHERE key=?',(key,))
            pending.record_family_decision(c,dict(self.case,id='owner-review'),
                    dict(decision='excluded',ordinary_only=True),'pending-family-review',
                    dict(reviews=rows),family,result['lots'])
            self.assertEqual(family_category.confirmed_owner(c,family)['category'],'excluded')
            self.assertEqual(pending.training_rows(c),[])
            owner=s.meta(c,key)
            self.assertFalse(family_category._matches_evidence(c,dict(owner,category='adult'),
                                                               family_category._current(c,family)))
            row['item']['nsfw_reason']='underage, changed evidence'
            s.save(c,nsfw_policy.REVIEW_KIND,row)
            self.assertFalse(family_category.confirmed_owner(c,family))

    def test_concrete_age_conflict_with_same_source_reopens_family(self):
        with s.db(self.database) as c:
            result=pending.materialize(c,self.folder,self.case,dict(decision='adult'))
            row=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.remember_review(c,dict(row['item'],nsfw=False,nsfw_status='',nsfw_reason='underage'))
            self.assertEqual(nsfw_policy.pending(c)['total'],1)
            self.assertNotIn(('general:'+str(self.interest['id']),result['family']),forum.inventory(c)[1])

    def test_new_vendor_with_same_identity_reopens_family(self):
        with s.db(self.database) as c:
            result=pending.materialize(c,self.folder,self.case,dict(decision='excluded'))
            row=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.remember_review(c,dict(row['item'],vendor='Other store',price=5555,nsfw_status=''))
            reopened=s.get(c,nsfw_policy.REVIEW_KIND,row['id'])
            self.assertEqual(reopened['state'],'pending')
            self.assertEqual({item['vendor'] for item in reopened['items']},{'Example','Other store'})
            self.assertEqual(pending.training_rows(c),[])

    def test_new_exclusion_invalidates_family_label(self):
        with s.db(self.database) as c:
            result=pending.materialize(c,self.folder,self.case,dict(decision='adult'))
            row=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.remember_review(c,dict(row['item'],nsfw=False,nsfw_status='excluded',nsfw_reason='Disallowed'))
            self.assertNotIn(('general:'+str(self.interest['id']),result['family']),forum.inventory(c)[1])
            self.assertEqual(pending.training_rows(c),[])

    def test_ambiguous_identity_and_model_feedback_abort_without_writes(self):
        with s.db(self.database) as c:
            item=s.rows(c,nsfw_policy.REVIEW_KIND)[0]['item'];key=nsfw_policy.identity(item)
            marker='edition:ambiguous:'+Item.model_validate(item).normalized()['key']
            s.remember(c,marker,True)
            with self.assertRaises(ValueError):pending.materialize(c,self.folder,self.case,dict(decision='adult'))
            self.assertEqual(s.library(c),[])
            s.remember(c,marker,False)
            s.remember(c,'nsfw:model-feedback:'+key,dict(decision='adult',signatures=[nsfw_policy.model_signature(c,item)]))
            with self.assertRaises(ValueError):pending.materialize(c,self.folder,self.case,dict(decision='excluded'))
            self.assertEqual(s.library(c),[])

    def test_two_quotes_with_same_identity_require_reconciliation(self):
        with s.db(self.database) as c:
            item=s.rows(c,nsfw_policy.REVIEW_KIND)[0]['item']
            nsfw_policy.remember_review(c,dict(item,vendor='Other store',price=5555))
            with self.assertRaisesRegex(ValueError,'несколько несовпадающих предложений'):
                pending.materialize(c,self.folder,self.case,dict(decision='excluded'))
            self.assertEqual(s.library(c),[])

    def test_production_entry_requires_actual_saved_answer(self):
        import sqlite3,json
        from contextlib import closing
        from duplicate_review_pilot import pilot_signature
        database=self.folder/'nsfw-retrained-audit.sqlite'
        plan=dict(created='today',rows=[dict(self.case,number=1,decision='adult')])
        with closing(sqlite3.connect(database)) as audit, audit:
            audit.execute('CREATE TABLE family_review_plan(signature,plan_json)')
            audit.execute('CREATE TABLE family_review_followups(signature,plan_json)')
            audit.execute('CREATE TABLE family_review_answers(case_id,decision,note,updated)')
            audit.execute('INSERT INTO family_review_plan VALUES (?,?)',(pilot_signature(plan),json.dumps(plan)))
        with s.db(self.database) as c:
            with self.assertRaises(ValueError):pending.apply_saved_answer(c,self.folder,self.case['id'])
            self.assertEqual(s.library(c),[])
        with closing(sqlite3.connect(database)) as audit, audit:
            audit.execute('INSERT INTO family_review_answers VALUES (?,?,?,?)',(self.case['id'],'excluded','Owner decision',now()))
        with s.db(self.database) as c:
            result=pending.apply_saved_answer(c,self.folder,self.case['id'])
            self.assertEqual(result['decision'],'excluded')
            self.assertTrue(all(group['archived'] for group in s.library(c)))
