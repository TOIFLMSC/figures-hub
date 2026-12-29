from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import os
import forum, forum_actions, my_collection, interest_art, storage as s
from domain import Settings, now


class CollectionTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(self.path)
        self.enterContext(patch.dict(os.environ,FIGURES_HUB_ALERTS='1'))
        with s.db(self.path) as c:
            q=dict(Settings(query='Aragorn',kind='Персонаж',notify=True).model_dump(),revision='test',franchise='Lord of the Rings')
            q['id']=s.save(c,'interests',q)
            item=dict(name='Aragorn Example Studio',maker='Example Studio',character='Aragorn',franchise='Lord of the Rings',variant='A',scale='1/6',vendor='Store',url='https://example.com/a',status='stock',price=12000,currency='RUB',date=now()[:10])
            hits,_=s.transfer(c,'interests',q,[item]);self.edition=hits[0]['key'];self.family=my_collection.family_key(c,self.edition,edition=True)
            s.remember(c,'forum:config',dict(chat='-10012345',bot_id=42))
            s.remember(c,'forum:button-owners',dict(chat='-10012345',ids=[1,2]))
            c.execute("INSERT INTO forum_topics(route,thread,title,state) VALUES('test',88,'Topic','ready')")
            c.execute("INSERT INTO forum_posts(route,family,root,state,ids,updated) VALUES('test',?,100,'sent','[100]',?)",(self.family,now()))

    def test_purchase_and_favorite_independent(self):
        with s.db(self.path) as c:
            self.assertEqual(my_collection.set_status(c,self.family,'add',self.edition)['status'],'want')
            self.assertEqual(my_collection.set_status(c,self.family,'owned')['edition'],self.edition)
            self.assertEqual(my_collection.set_status(c,self.family,'add')['status'],'owned')
            self.assertTrue(my_collection.favorite(c,self.family,True,enqueue=False))
            self.assertFalse(my_collection.favorite(c,self.family,False,enqueue=False))
            self.assertEqual(my_collection.report(c)[self.family]['status'],'owned')
            my_collection.set_status(c,self.family,'remove')
            self.assertEqual(my_collection.report(c),{})

    def test_controls_and_both_accounts(self):
        with patch.dict(os.environ,FIGURES_HUB_ALERTS='0'),patch.object(forum_actions.transport,'_call') as blocked:
            self.assertFalse(forum_actions.control_tick(self.path))
            blocked.assert_not_called()
        with patch.object(forum_actions.transport,'_call',return_value={'message_id':101}) as call:
            self.assertTrue(forum_actions.control_tick(self.path))
            self.assertEqual(call.call_args.args[0],'sendMessage')
            self.assertEqual(call.call_args.args[1]['reply_parameters']['message_id'],100)
        with s.db(self.path) as c:
            self.assertEqual(json.loads(c.execute('SELECT ids FROM forum_posts').fetchone()[0]),[100,101])
            def click(uid,action,chat=-10012345,mid=101):
                return forum_actions.callback(c,{'from':{'id':uid},'message':{'chat':{'id':chat},'message_id':mid,'message_thread_id':88},'data':action})
            self.assertIn('Доступ',click(3,'fav'))
            self.assertIn('Доступ',click(1,'fav',-10012346))
            self.assertIn('не связана',click(1,'fav',mid=102))
            self.assertEqual(click(2,'buy'),'Моя коллекция · К покупке')
            my_collection.set_status(c,self.family,'owned')
            self.assertEqual(click(1,'buy'),'Моя коллекция · В коллекции')
            with patch.object(my_collection.comparisons,'enqueue'),patch.object(my_collection.comparisons,'cancel'):
                self.assertEqual(click(1,'fav'),'Добавлено в избранное')
                self.assertEqual(click(2,'unfav'),'Убрано из избранного')
            self.assertFalse(c.execute('SELECT favorite FROM editions WHERE key=?',(self.edition,)).fetchone()[0])

    def test_exact_art_matching(self):
        q={'query':'Takamine-san','kind':'Тайтл','aliases':['Haite Kudasai, Takamine-san']}
        candidate={'id':1,'title':{'romaji':'Haite Kudasai, Takamine-san'},'format':'TV','coverImage':{'large':'https://s4.anilist.co/cover.jpg'},'siteUrl':'https://anilist.co/anime/1'}
        self.assertEqual(interest_art.choose(q,[candidate]),(candidate['coverImage']['large'],candidate['siteUrl']))
        self.assertIsNone(interest_art.choose(q,[dict(candidate,isAdult=True)]))
