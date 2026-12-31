"""End-to-end scheduling and favorites with a synthetic, isolated Telegram intake."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from domain import Item
import app
import forum
import forum_inbox
import nsfw_policy
import nsfw_visual_learning as visual
import review_priority
import storage as s


def fixture(folder):
    path=folder/'personal.sqlite'
    s.setup(path)
    with s.db(path) as c:
        s.remember(c,'forum:config',dict(chat='-100111',inbox='-100222',cursor=10))
    page=[dict(id=i,group=str(i),url=f'https://t.me/example_shop/{i}') for i in (11,12)]
    with patch.object(forum_inbox.transport,'inbox_page',return_value=(page,12)):
        assert forum_inbox.poll(path)
    with s.db(path) as c:
        from test_repost_composition import prepare_pair
        prepare_pair(c,11)
    return path


class PriorityTests(TestCase):
    def setUp(self):
        self.folder=Path(self.enterContext(TemporaryDirectory()))
        self.path=fixture(self.folder)
        self.client=self.enterContext(TestClient(app.create_app(self.folder,False)))
        self.client.headers.update({'X-Tirazh':'1'})

    def test_choose_dismiss_and_refresh(self):
        def state():return self.client.get('/api/state').json()
        pending,shared=state()['pendingFavorites']
        self.assertEqual((pending['id'],shared['id'],len(shared['choices'])),(12,11,2))
        self.assertEqual(self.client.post('/api/repost/choose',json=dict(id=11,key='wrong')).status_code,409)
        choice=next(d for d in shared['choices'] if 'DLC' in d['label'])
        self.assertEqual(self.client.post('/api/repost/choose',json=dict(id=11,key=choice['key'])).status_code,200)
        self.assertEqual(self.client.post('/api/repost/dismiss',json=dict(id=11)).status_code,409)
        self.assertEqual(self.client.post('/api/repost/dismiss',json=dict(id=12)).status_code,200)
        current=state()
        self.assertEqual(current['pendingFavorites'],[])
        self.assertEqual([q['kind'] for q in current['interests']],['Персонаж'])
        with s.db(self.path) as c:
            key=c.execute("SELECT edition FROM forum_inbox WHERE id=11").fetchone()[0]
            self.assertEqual(c.execute('SELECT favorite FROM editions WHERE key=?',(key,)).fetchone()[0],1)
            self.assertEqual(review_priority.ranks(c)[key],0)
        self.assertEqual(len([g for g in current['library'] if g['favorite']]),1)
        self.client.post('/api/edition',json=dict(key=key)).raise_for_status()
        with s.db(self.path) as c:self.assertNotEqual(review_priority.ranks(c).get(key),0)

    def test_pending_before_limit_and_job_order(self):
        with s.db(self.path) as c:
            for i in range(12,72):
                d=Item(name='Hero '+str(i),vendor='Shop',price=1700,url=f'https://t.me/example_shop/{i}').model_dump()
                number=s.save(c,'nsfw_reviews',dict(item=d,state='pending',key=str(i)))
                if i==12:first=number
            self.assertEqual(nsfw_policy.pending(c,1)['items'][0]['id'],first)
            self.assertEqual(nsfw_policy.pending(c,0),dict(total=60,items=[]))
            targeted=dict(kind='feed',posts=[dict(url='https://t.me/EXAMPLE_SHOP/12')],historical=True)
            live=dict(kind='interests')
            ordinary=dict(kind='feed',posts=[dict(url='https://t.me/example_shop/27')])
            self.assertEqual(review_priority.job_order(c,[ordinary,live,targeted]),[targeted,live,ordinary])

    def test_provisional_star_is_local_until_verified(self):
        with s.db(self.path) as c:
            key=c.execute('SELECT key FROM editions LIMIT 1').fetchone()[0]
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(key,))
            c.execute("UPDATE forum_inbox SET edition=?,owned=1,state='В работе' WHERE id=11",(key,))
            self.assertEqual(review_priority.ranks(c)[key],0)
            self.assertFalse(any(route==forum.FAVORITES for route,_ in forum.inventory(c)[1]))
            c.execute("UPDATE forum_inbox SET state='Добавлено' WHERE id=11")
            self.assertTrue(any(route==forum.FAVORITES for route,_ in forum.inventory(c)[1]))
            c.execute("UPDATE forum_inbox SET owned=0,state='В работе' WHERE id=11")
            self.assertTrue(any(route==forum.FAVORITES for route,_ in forum.inventory(c)[1]))

    def test_pending_category_action_opens_correct_review_without_interest(self):
        with s.db(self.path) as c:
            url='https://t.me/example_shop/12'
            post=dict(url=url,source='https://t.me/example_shop',text='Предзаказ открыт\nПолная стоимость: 1700 ₽')
            d=Item(name='Forest statue',vendor='Shop',character='Hero',franchise='Forest',
                   price=1700,nsfw_status='review',url=url,source_fingerprint=s.digest(post['text'])).model_dump()
            forum_inbox.commit(c,dict(id=12),[d],[],post)
        preview=self.client.get('/api/state').json()['pendingFavorites'][0]
        review=preview['categoryReview']
        self.assertTrue(review)
        queued=self.client.get('/api/nsfw/reviews',params={'review':review}).json()['items']
        self.assertEqual((queued[0]['id'],queued[0]['priority']),(review,0))
        self.client.post('/api/nsfw/review',json=dict(id=review,decision='adult',
                         version=queued[0]['version'])).raise_for_status()
        state=self.client.get('/api/state').json()
        self.assertFalse(any(r['id']==12 for r in state['pendingFavorites']))
        self.assertTrue(any(g['favorite'] for g in state['library']))

    def test_model_keeps_priority_through_image_selection(self):
        dataset=self.folder/'dataset.json'
        rows=[dict(label='pending',id=i,files=[file],priority=i,media='m',input='ok')
              for i,file in [(3,'a'),(0,'z'),(1,'b')]]
        dataset.write_text(json.dumps(dict(rows=rows)),'utf8')
        def scores(items,models,open_head,embeddings):
            self.assertEqual([r['id'] for r in items],[0,1,3])
            embeddings('test')
            return []
        with patch.object(visual,'model_rows',side_effect=lambda f,r,**kw:r), \
                patch.object(visual,'score_rows',side_effect=scores),patch.object(visual,'encode_images') as encode, \
                patch('mlhub_release.prediction_records',return_value={'model':{}}):
            visual.predict_pending(dataset,self.folder,self.folder,model_ids=['model'])
            self.assertEqual(encode.call_args.args[-1],['z','b','a'])
