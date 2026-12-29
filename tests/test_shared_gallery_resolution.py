import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from domain import Item,digest
import shared_gallery_resolution as gallery
import storage
import albums


class SharedGalleryTests(TestCase):
    def test_named_roster_preserves_every_single_and_rejects_incomplete_or_mixed_sales(self):
        base=dict(maker='Studio',franchise='Show',price=120,currency='RUB',status='preorder',
                  shop_id=7,url='https://t.me/shop/123',source_fingerprint='post',photo_scope='shared',
                  scale='1/6',vendor='Shop',variant='',deposit=20,evidence='Артикул 12345')
        names=['Aria','Bella','Corey','Dee','Erik','Fin']
        names_csv=', '.join(names)
        singles=[dict(base,name=name+' 1/6',character=name) for name in names]
        full=dict(base,name='Show — '+names_csv+' (набор из шести)',character=names_csv,
                  variant='Набор из шести персонажей',price=660,deposit=110)
        self.assertTrue(gallery.pending_options([*singles,full]))
        self.assertTrue(gallery.pending_options([full,*reversed(singles)]))
        for change in (dict(character='Fin'),dict(name='Other 1/6'),dict(scale='1/4'),
                       dict(variant='на выбор'),dict(evidence='Артикул 33333'),dict(evidence=''),
                       dict(deposit=150),dict(photo_scope=''),dict(source_fingerprint='old'),
                       dict(price=None),dict(status='sold'),dict(maker='Other')):
            self.assertFalse(gallery.pending_options([full,dict(singles[0],**change),*singles[1:]]),change)
        for change in (dict(character=names_csv.replace('Corey','Other')),dict(price=800),
                       dict(name='Other'),dict(variant='Набор из пяти персонажей'),dict(price=120),
                       dict(name='Show — '+names_csv+' (набор из пяти)')):
            self.assertFalse(gallery.pending_options([dict(full,**change),*singles]),change)
        self.assertFalse(gallery.pending_options([full,*singles[:-1]]))
        self.assertFalse(gallery.pending_options(singles))

    def test_pair_of_named_singles_needs_the_exact_combined_product(self):
        common=dict(maker='Studio',franchise='',price=100,currency='CNY',status='preorder',
                    url='https://t.me/shop/1',shop_id=2,source_fingerprint='original',photo_scope='shared',
                    scale='1/6',vendor='Shop',variant='Отдельная статуя')
        a,b=[dict(common,name=s,character=s) for s in ['Alice','Bobby']]
        pair=dict(common,price=180,name='Alice & Bobby',character='Alice, Bobby',variant='Парный набор')
        self.assertTrue(gallery.pending_options([a,b,pair]))
        for label in ('отдельная статуя','на выбор'):
            mixed=[dict(a,variant='на выбор'),dict(b,variant=label),dict(pair,name='Alice & Clara')]
            self.assertFalse(gallery.pending_options([dict(x,franchise='Show') for x in mixed]))
        for change in (dict(name='Alice & Clara'),dict(price=90),dict(variant='Доставка из Китая'),
                       dict(variant='Набор из трёх статуй'),dict(character='Bobby, Bobby'),dict(price=300)):
            self.assertFalse(gallery.pending_options([a,b,dict(pair,**change)]),change)
            self.assertFalse(gallery.pending_options([dict(x,franchise='Show') for x in (a,b,dict(pair,**change))]),change)

    def test_roster_cannot_share_a_price_correction_across_named_singles(self):
        import pending_family_resolution as pending
        path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        storage.setup(path)
        singles=[dict(name=name,character=name,price=100,currency='CNY',url='https://t.me/example/123',
                      source_fingerprint='post',variant='') for name in ('Alice','Bella')]
        with storage.db(path) as c:
            pending.check_roster_quotes(c,singles)
            for price in (None,200):
                storage.remember(c,'source-quote:'+digest(singles[0]['url'],'post',''),
                                 dict(price=price,currency='CNY',published_only=True))
                with self.assertRaises(ValueError):
                    pending.check_roster_quotes(c,singles)

    def test_matrix_requires_all_four_paid_base_and_color_combinations(self):
        common=dict(maker='Studio',franchise='Story',character='Hero',model_family='Hero',scale='1/4',
                    url='https://t.me/shop/123',source_fingerprint='post',photo_scope='shared',vendor='Shop',
                    price=100,deposit=20,evidence='Артикул 72345',currency='RUB',status='preorder')
        rows=[]
        for height,tier,base in [(40,'низкая','простая'),(75,'высокая','высокая')]:
            for color in ['белая','чёрная']:
                title=f'{tier} версия, {color} одежда'
                rows.append(dict(common,name='Hero — '+title,variant=title+', две головы и '+base+' база',height_cm=height))
        self.assertTrue(gallery.pending_options(rows))
        self.assertFalse(gallery.pending_options(rows[:-1]))
        self.assertFalse(gallery.pending_options(rows[:-1]+[dict(rows[-1],height_cm=40)]))

    def test_separately_priced_heights_and_two_solo_forms_with_set(self):
        base=dict(maker='Studio',franchise='Story',character='Hero',model_family='Hero',scale='1/6',
                  url='https://t.me/shop/123',source_fingerprint='post',photo_scope='shared',vendor='Shop',
                  price=100,currency='RUB',status='preorder')
        a=dict(base,name='Hero — A',variant='A, 63 см',height_cm=63)
        b=dict(base,name='Hero — B',variant='B, 127 см',height_cm=127,price=175)
        self.assertTrue(gallery.pending_options([a,b]))
        for change in (dict(height_cm=128),dict(height_cm=63),dict(name='Other — B'),dict(name='Hero 1/4 — B'),
                       dict(name='Hero — версия B, 63 см'),
                       dict(variant='B, 127 см, доставка из Китая')):
            self.assertFalse(gallery.pending_options([a,dict(b,**change)]))
        rows=[dict(base,name='Hero — '+label,variant=label,price=price,height_cm=height)
              for label,price,height in [('Blue Form',150,33),('Red Form',120,30),('Blue + Red Set',255,None)]]
        self.assertTrue(gallery.pending_options(rows))
        rows[2].update(name='Hero — Blue + Green Set',variant='Blue + Green Set')
        self.assertFalse(gallery.pending_options(rows))

    def test_pending_explicit_pair_is_complete_and_does_not_rewrite_its_label(self):
        base=dict(maker='Studio',franchise='Story',price=20,currency='RUB',status='preorder',
                  url='https://t.me/shop/123',source_fingerprint='post',photo_scope='shared',
                  scale='1/6',vendor='Shop',variant='')
        a,b=[dict(base,name=name,character=name) for name in ('Alice','Bella')]
        pair=dict(base,name='Alice & Bella',character='Alice, Bella',variant='Парный набор с общей подставкой',price=35)
        self.assertTrue(gallery.pending_options([a,b,pair]))
        self.assertEqual(pair['variant'],'Парный набор с общей подставкой')
        for other in (dict(pair,price=20),dict(pair,character='Alice, Clara'),dict(pair,variant='Набор из трёх статуй'),
                      dict(pair,source_fingerprint='edited'),dict(pair,variant='Парный комплект доставка из Китая')):
            self.assertFalse(gallery.pending_options([a,b,other]))
        self.assertFalse(gallery.pending_options([a,pair]))

    def test_pending_codes_need_matching_titles_and_separate_codes(self):
        base=dict(maker='Studio',franchise='Story',character='Hero',model_family='Hero 3.0',scale='1/6',
                  url='https://t.me/shop/123',source_fingerprint='post',photo_scope='shared',vendor='Shop',
                  price=100,currency='RUB',status='preorder')
        rows=[dict(base,name=f'Hero 3.0 — {code} 1/6',variant='3.0, '+code) for code in 'ABCD']
        self.assertTrue(gallery.pending_options(rows))
        for change in (dict(variant='3.0, A'),dict(name='Unrelated — D 1/6'),dict(variant='3.0, C',name='Hero 3.0 — C 1/6'),
                       dict(variant='3.0, D, подарок от продавца'),dict(evidence='SKU AA-3 SKU BB-4')):
            self.assertFalse(gallery.pending_options(rows[:-1]+[dict(rows[-1],**change)]))

    def test_equal_prices_keep_individual_lines_in_family(self):
        import duplicate_review_queue as queue
        a=dict(name='Alice',variant='A',price=12300,currency='RUB',vendor='Shop',url='https://t.me/shop/123')
        b=dict(a,name='Bella',variant='B')
        card=queue.card(a,[a,b],[],'A',separate_terms=True)
        self.assertEqual(card.count('<li>'),2)
        self.assertIn('Bella',card)

    def test_exact_post_same_model_variants_are_eligible_but_owner_veto_wins(self):
        source='https://t.me/example_shop/42'
        first=dict(name='Hero Standard Version',model_family='Hero',variant='Standard Version',character='Hero',franchise='',maker='Studio',scale='1/6',source_fingerprint='fp')
        second=dict(first,name='Hero Deluxe Version',variant='Deluxe Version')
        offers=[dict(item=first,edition='a',family='x',variant='a',manual=0),dict(item=second,edition='b',family='y',variant='b',manual=0)]
        with sqlite3.connect(':memory:') as c:
            c.row_factory=sqlite3.Row
            c.execute('CREATE TABLE family_members(edition TEXT,family TEXT)')
            c.executemany('INSERT INTO family_members VALUES (?,?)',[('a','x'),('b','y')])
            c.execute('CREATE TABLE duplicate_feedback(left_key TEXT,right_key TEXT,decision TEXT)')
            self.assertEqual(gallery.source_scope(c,source,offers,[],{}),('merge-candidate',['a','b']))
            self.assertEqual(gallery.source_scope(c,source,offers,[],{'grouping':'distinct'})[0],'separate-models')
            c.execute("INSERT INTO duplicate_feedback VALUES ('a','b','distinct')")
            self.assertEqual(gallery.source_scope(c,source,offers,[],{})[0],'conflicting-owner-choice')

    def test_common_character_list_does_not_join_distinct_characters(self):
        base=dict(maker='Studio',franchise='Story')
        self.assertFalse(gallery.same_model_entities([dict(base,character='Alice / Bella'),dict(base,character='Alice'),dict(base,character='Bella')]))

    def test_bust_and_statue_lines_require_distinct_characters_and_no_joint_set(self):
        bust=dict(character='Алиса',model_family='Alice — бюст',variant='Бюст, обычный цвет')
        statue=dict(character='Белла',model_family='Bella',variant='Две статуи, короткие и длинные волосы')
        self.assertTrue(gallery.bust_and_statues([bust],[statue]))
        self.assertTrue(gallery.bust_and_statues([statue,dict(statue,variant='Короткие волосы')],[bust]))
        self.assertFalse(gallery.bust_and_statues([bust,dict(bust,variant='Deluxe bust + statue')],[statue]))
        self.assertFalse(gallery.bust_and_statues([statue,dict(statue,variant='Deluxe poster')],[bust]))
        for change in (dict(name='Statue + bust'),dict(evidence='Deluxe statue + bust'),dict(variant='Statue + two busts')):
            self.assertFalse(gallery.bust_and_statues([bust],[dict(statue,**change)]))
        self.assertFalse(gallery.bust_and_statues([bust],[dict(statue,character='Алиса')]))
        self.assertFalse(gallery.bust_and_statues([bust],[dict(statue,evidence='Набор с бюстом Алисы и статуей Alice')]))
        self.assertFalse(gallery.bust_and_statues([bust],[dict(statue,variant='Комплект с Алисой',name='Alice & Bella')]))

    def test_paid_options_need_the_same_model_and_explicit_single_source(self):
        base=dict(maker='Studio',franchise='Story',character='Hero',name='Hero 1/6',model_family='Hero',
                  scale='1/6',url='https://t.me/shop/1',source_fingerprint='caption',currency='RUB',price=1800)
        a=dict(base,variant='С чулками')
        b=dict(base,variant='Без чулок')
        self.assertTrue(gallery.verified_source_options([a,b]))
        for change in (dict(model_family='Hero Summer'),dict(price=None),dict(variant='С чулками'),
                       dict(url='https://t.me/shop/2'),dict(character='Another'),dict(maker='Other'),
                       dict(variant='Из Китая'),dict(variant='Бонус от магазина'),dict(source_fingerprint='other')):
            self.assertFalse(gallery.verified_source_options([a,dict(b,**change)]))

    def test_paid_appearance_options_require_one_model_and_comparable_terms(self):
        base=dict(maker='Studio',franchise='Story',character='Hero',name='Hero 1/6',model_family='Hero',
                  scale='1/6',height_cm=30,url='https://t.me/shop/1',source_fingerprint='caption',
                  currency='RUB',price=1800,photo_scope='shared',status='preorder')
        for pair in [('Чёрное платье','Красное платье'),('Чёрное платье','Синее платье'),('Светлые волосы','Серые волосы'),
                     ('С подсветкой','Без подсветки'),('С чёлкой','Без чёлки'),
                     ('Стеклянные глаза','Глаза-декали'),('Открытые глаза','Закрытые глаза'),
                     ('Босая','В чулках'),('TF Edition','Simple Edition')]:
            a,b=[dict(base,variant=label) for label in pair]
            self.assertTrue(gallery.verified_source_options([a,b]),pair)
            self.assertFalse(gallery.verified_source_options([a,dict(b,height_cm=35)]))
            self.assertFalse(gallery.verified_source_options([a,dict(b,price=None)]))
            self.assertFalse(gallery.verified_source_options([a,dict(b,variant=pair[0])]))
            self.assertFalse(gallery.verified_source_options([a,dict(b,variant='Бонус от продавца')]))
        self.assertFalse(gallery.verified_source_options([dict(base,variant='С открыткой'),dict(base,variant='Без открытки')]))
        self.assertTrue(gallery.verified_source_options([dict(base,variant='С открыткой',price=2000),
                                                        dict(base,variant='Без открытки')]))
        for gift in (dict(preorder_bonus='Открытка'),dict(tags=['Бонус за предзаказ: открытка'])):
            self.assertFalse(gallery.verified_source_options([dict(base,variant='С открыткой',price=2000,**gift),
                                                             dict(base,variant='Без открытки')]))
        a,b=[dict(base,variant=label) for label in ('Чёрное платье','Красное платье')]
        self.assertTrue(gallery.verified_source_options([dict(a,name='Hero — в чёрном платье'),
                                                        dict(b,name='Hero — в синем платье',variant='Синее платье')]))
        for first,second in [
            (dict(evidence='Арт.: 12345'),dict(evidence='Арт.: 56789')),
            (dict(evidence='Артикул: 12345-A'),dict(evidence='Артикул: 12345-B')),
            (dict(evidence='Артикул: 12345, артикул: 56789'),{}),
            (dict(name='Hero Standing Pose'),dict(name='Hero Sitting Pose')),
            (dict(name='Hero Standard Edition'),dict(name='Hero Standard Edition',height_cm=34)),
            (dict(name='Hero Standard Edition',variant='Бонус за предзаказ'),dict(name='Hero Standard Edition'))]:
            self.assertFalse(gallery.verified_source_options([dict(a,**first),dict(b,**second)]), (first,second))

    def test_complete_explicit_bundle_requires_every_member(self):
        base=dict(maker='Studio',franchise='Story',scale='1/6',url='https://t.me/shop/1',
                  source_fingerprint='caption',currency='RUB',price=1800)
        a=dict(base,name='Hero',character='Hero')
        b=dict(base,name='Friend',character='Friend')
        both=dict(base,name='Hero & Friend',character='Hero, Friend',variant='Набор из двух статуй',price=3400)
        self.assertTrue(gallery.verified_source_options([both,a,b]))
        self.assertFalse(gallery.verified_source_options([a,b]))
        self.assertFalse(gallery.verified_source_options([a,b,dict(both,price=None)]))
        self.assertFalse(gallery.verified_source_options([a,b,dict(both,price=1800)]))
        self.assertFalse(gallery.verified_source_options([a,b,dict(both,character='Hero, Stranger')]))
        self.assertFalse(gallery.verified_source_options([a,b,dict(both,source_fingerprint='another post')]))
        statues=[dict(both,height_cm=None),dict(a,height_cm=38),dict(b,height_cm=34)]
        self.assertTrue(gallery.verified_source_options(statues))
        self.assertFalse(gallery.verified_source_options([dict(both,height_cm=38),*statues[1:]]))
        self.assertFalse(gallery.verified_source_options([statues[0],statues[1],dict(b,scale='1/4')]))
        self.assertFalse(gallery.verified_source_options([statues[0],statues[1],dict(b,maker='Different Studio')]))
        self.assertFalse(gallery.verified_source_options([dict(both,variant='Set of three statues'),a,b]))
        self.assertFalse(gallery.verified_source_options([both,dict(a,character='Hero / Alias'),dict(b,character='Friend / Alias')]))
        self.assertFalse(gallery.complete_character_set([dict(both,character='Hero',model_family='Hero'),
                      dict(a,model_family='Hero',variant='Standard Edition'),dict(a,model_family='Hero',variant='Deluxe Edition')]))
        for variant in ('Парный набор','Набор двух статуй с дополнительной головой Friend'):
            pair=dict(both,variant=variant)
            self.assertTrue(gallery.verified_source_options([pair,a,b]))
            self.assertFalse(gallery.verified_source_options([pair,a]))
            self.assertFalse(gallery.verified_source_options([pair,a,dict(b,character='Other')]))
        self.assertFalse(gallery.verified_source_options([both,a]))
        self.assertFalse(gallery.verified_source_options([both,a,dict(b,character='Other')]))
        self.assertFalse(gallery.verified_source_options([both,a,dict(b,price=4200)]))
        with sqlite3.connect(':memory:') as c:
            c.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
            c.execute('CREATE TABLE duplicate_feedback(left_key TEXT,right_key TEXT,decision TEXT)')
            offers=[dict(item=d,edition=str(i),variant=str(i),family='family',manual=0,files=['shared'])
                    for i,d in enumerate((both,a,b))]
            for i,entry in enumerate(offers):
                entry['item']['lot']=str(i)
            def scope():
                return gallery.source_scope(c,base['url'],offers,[both,a,b],{})
            self.assertEqual(scope(),('family-gallery','family'))
            c.execute("INSERT INTO duplicate_feedback VALUES ('0','1','distinct')")
            self.assertNotEqual(scope()[0],'family-gallery')

    def test_reviewed_imports_expire_on_any_source_or_gallery_change(self):
        source='https://t.me/example_shop'
        url=source+'/42'
        with sqlite3.connect(':memory:') as c:
            c.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
            key='feed:latest:'+digest(source,url)
            storage.remember(c,key,'v1')
            items=[dict(url=url,source_url=source,source_fingerprint=rev,shop_id=1,
                        price=100,lot=rev,character='Hero',name='Hero '+rev) for rev in ('a','b')]
            offers=[dict(item=d,edition=d['lot'],variant='one',family='f',files=['photo']) for d in items]
            owner=dict(grouping='variants',families=['f'],listings=['a','b'],fingerprints=['a','b'],
                       feed_versions=['v1'],reviewed_revisions=gallery.reviewed_revisions(c,offers,[]))
            def scope():
                return gallery.source_scope(c,url,offers,[],owner)
            self.assertEqual(scope(),('family-gallery','f'))
            items[0]['source_fingerprint']='b'
            self.assertEqual(scope()[0],'changed-source')
            items[0]['source_fingerprint']='a'
            items[0]['price']=110
            self.assertEqual(scope()[0],'changed-source')
            items[0]['price']=100
            offers[0]['files']=['other']
            self.assertEqual(scope()[0],'changed-source')
            offers[0]['files']=['photo']
            storage.remember(c,key,'v2')
            self.assertEqual(scope()[0],'changed-source')

    def test_individual_photo_scope_expires_when_the_post_version_changes(self):
        folder=Path(self.enterContext(TemporaryDirectory()));database=folder/'personal.sqlite';storage.setup(database)
        source='https://t.me/example_shop';url=source+'/42'
        item=Item(name='Hero',character='Hero',franchise='Story',maker='Studio',vendor='Shop',url=url,source_url=source,price=10,source_fingerprint='caption',source_photo_count=3,photo_scope='shared').normalized()
        key='feed:latest:'+digest(source,url)
        with storage.db(database) as c:
            storage.store_item(c,item)
            storage.remember(c,key,'v1')
            storage.remember(c,'owner-photo-scope:'+item['lot'],dict(scope='individual',url=url,fingerprint='caption',feed_version='v1',photo_count=3))
            storage.store_item(c,item)
            self.assertEqual(json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(item['lot'],)).fetchone()[0])['photo_scope'],'')
            storage.remember(c,key,'v2');storage.store_item(c,item)
            self.assertEqual(json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(item['lot'],)).fetchone()[0])['photo_scope'],'shared')

    def test_family_owner_category_is_bound_to_the_reviewed_gallery(self):
        folder=Path(self.enterContext(TemporaryDirectory()));database=folder/'personal.sqlite';storage.setup(database)
        url='https://t.me/example_shop/42'
        item=Item(name='Hero',character='Hero',franchise='Story',maker='Studio',vendor='Shop',url=url,
                  price=10,status='preorder',source_fingerprint='caption').normalized()
        with storage.db(database) as c:
            storage.store_item(c,item)
            family=c.execute('SELECT m.family FROM family_members m JOIN listings l ON l.edition=m.edition WHERE l.lot=?',(item['lot'],)).fetchone()[0]
            albums.attach(c,item['lot'],['a'*64+'.jpg'])
        report=dict(cases=[dict(family=family,disposition='individual',sources=[url])],
                    sources=[dict(source=url,target=family,disposition='individual')])
        with patch.object(albums,'usable',return_value=True):
            with storage.db(database) as c:
                storage.remember(c,'shared-gallery-owner:'+digest(url),dict(category='adult',grouping='individual',
                    families=[family],listings=[item['lot']],fingerprints=['stale'],feed_versions=[],note='Old',at='then'))
            self.assertEqual(gallery.family_dataset(folder,report)['rows'][0]['owner_category'],'')
            row=gallery.family_dataset(folder,report)['rows'][0]
            with storage.db(database) as c:
                storage.remember(c,'family-category-owner:'+family,dict(category='excluded',note='Ordinary model',at='now',
                    **{key:row[key] for key in ('input','text_input','evidence','media','source_urls','variants')}))
            self.assertEqual(gallery.family_dataset(folder,report)['rows'][0]['owner_category'],'excluded')
            with storage.db(database) as c:
                albums.attach(c,item['lot'],['b'*64+'.jpg'])
            self.assertEqual(gallery.family_dataset(folder,report)['rows'][0]['owner_category'],'')

    def test_family_training_inherits_held_pending_group(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        base=dict(rows=[dict(id=1,label='pending',group='held',pilot_held=True,characters=['hero'],families=[],files=[])],coverage={})
        family=dict(rows=[dict(id='F-model',owner_category='adult',characters=['hero'],families=['model'],files=[])])
        rows=gallery.augment_training(folder,base,family)['rows']
        self.assertEqual(rows[0]['group'],rows[1]['group'])
        self.assertTrue(rows[1]['pilot_held'])

    def test_family_exclusion_defers_when_text_disagrees(self):
        scores={key:{'score':score} for key,score in [('clip-image',.1),('clip-per-frame',.2),('dinov2-image',.15),('dinov2-fusion',.1),('text',.94)]}
        required=set(scores)-{'text'}
        self.assertEqual(gallery.family_category_proposal(scores,required)['decision'],'uncertain')
        self.assertEqual(gallery.family_category_proposal(scores,required)['visual_suggestion'],'excluded')
        scores['text']['score']=.1
        self.assertEqual(gallery.family_category_proposal(scores,required)['decision'],'excluded')
        scores['text']['score']=.95;scores['dinov2-fusion']['score']=.85;scores['clip-per-frame']['score']=.65
        self.assertEqual(gallery.family_category_proposal(scores,required)['decision'],'uncertain')
        scores['dinov2-image']['score']=.7
        proposal=gallery.family_category_proposal(scores,required)
        self.assertEqual(proposal['decision'],'adult')
        self.assertEqual(proposal['method'],'family-supported')

    def test_family_prediction_rejects_stale_fusion_text(self):
        folder=Path(self.enterContext(TemporaryDirectory()));modes={k:k for k in ('clip-image','clip-per-frame','dinov2-image','dinov2-fusion','text')}
        row=dict(id='F-model',input='photos',text_input='text-current',fusion_input='both-current',previous='excluded',owner_category='')
        forecasts=[dict(id=row['id'],model=mode,score=.2,input='text-current' if mode=='text' else 'both-old' if mode=='dinov2-fusion' else 'photos') for mode in modes]
        with self.assertRaisesRegex(ValueError,'stale family prediction'):
            gallery.family_results(folder,dict(rows=[row],captured='now'),forecasts,modes,render_page=False)
