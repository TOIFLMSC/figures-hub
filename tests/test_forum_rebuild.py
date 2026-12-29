from pathlib import Path
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from domain import Settings,now
from PIL import Image
import albums
from duplicate_review_live import Review
import forum
import forum_actions
import forum_rebuild as rebuild
import forum_transport as transport
import rebuild_collection as collection
import storage as s


class ForumRebuildTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        s.setup(self.path);self.document={'cases':[]};Review(self.path,self.document)
        self.remote={1:dict(title='General',closed=False,bot_ids=[],other_ids=[]),
                     10:dict(title='Hero One',closed=False,bot_ids=[100,101],other_ids=[102]),
                     11:dict(title='Hero Two',closed=False,bot_ids=[110],other_ids=[]),
                     12:dict(title='⭐ Избранное',closed=False,bot_ids=[120],other_ids=[]),
                     13:dict(title='Archived',closed=True,bot_ids=[130],other_ids=[131]),
                     14:dict(title='Unmapped',closed=False,bot_ids=[140],other_ids=[141])}
        with s.db(self.path) as c:
            self.routes=[];revisions={}
            for index,label in enumerate(('Hero One','Hero Two')):
                q=dict(Settings(query=label,kind='Персонаж',notify=True).model_dump(),revision='rev',canonical=label)
                q['id']=s.save(c,'interests',q);revisions[str(q['id'])]='rev'
                route='character:'+str(q['id']);self.routes.append(route)
                items,_=s.transfer(c,'interests',q,[dict(name=label,maker='Studio',character=label,franchise='Story',vendor='Shop',
                    url=f'https://shop.example/{index}',price=100,status='preorder',date=now()[:10])],live=True)
                image=BytesIO();Image.new('RGB',(16,16),'red').save(image,'PNG')
                albums.attach(c,items[0]['lot'],[albums.cache(self.path.parent,image.getvalue())])
                c.execute('INSERT INTO forum_topics(route,title,thread,state) VALUES(?,?,?,?)',(route,label,10+index,'ready'))
            c.execute('INSERT INTO forum_topics(route,title,thread,state) VALUES(?,?,?,?)',(forum.FAVORITES,'⭐ Избранное',12,'ready'))
            c.execute('INSERT INTO forum_topics(route,title,thread,state) VALUES(?,?,?,?)',('general:archive','Archived',13,'closed'))
            c.execute("INSERT INTO forum_posts(route,family,state,root,ids) VALUES(?,?,'sent',100,'[100,101]')",(self.routes[0],'obsolete'))
            s.remember(c,'forum:config',dict(chat='-100123456',bot_id=42));s.remember(c,'notifications:hold',True)
            s.remember(c,'forum:button-owners',dict(chat='-100123456',ids=[7]))
            s.remember(c,collection.KEY,dict(phase='collecting',generation='g',revisions=revisions,tg_sources=[],vk_sources=[],previous_hold=False))
        self.enterContext(patch.object(transport,'inspect_forum',side_effect=lambda chat:[dict(topic=k,title=v['title'],closed=v['closed']) for k,v in self.remote.items()]))
        self.enterContext(patch.object(transport,'inspect_topic',side_effect=self.inspect))
        self.delete_posts=self.enterContext(patch.object(transport,'delete_posts',side_effect=self.remove_posts))
        self.delete_topic=self.enterContext(patch.object(transport,'delete_archived_topic',side_effect=lambda chat,topic,bot_id,approved:self.remote.pop(topic,None)))
        self.controls=self.enterContext(patch.object(transport,'verify_controls',return_value=True))

    def inspect(self,chat,topic,bot_id,offset=0):
        value=self.remote.get(topic)
        return dict(topic=topic,exists=bool(value),done=True,cursor=None,**(dict(value) if value else dict(bot_ids=[],other_ids=[])))

    def remove_posts(self,chat,topic,bot_id,ids):
        self.remote[topic]['bot_ids']=[value for value in self.remote[topic]['bot_ids'] if value not in ids]
        return True

    def prepare(self):return rebuild.prepare(self.path,self.document)

    def clean(self,confirmation,other=True):return rebuild.cleanup(self.path,confirmation,include_other_in_archives=other,document=self.document)

    def test_cleanup_then_one_route_with_real_ledger_and_buttons(self):
        plan=self.prepare()
        self.assertEqual(plan['phase'],'prepared');self.assertEqual({t['thread'] for t in plan['topics']},{10,11,12,13,14})
        with self.assertRaisesRegex(ValueError,'подтверждение'):self.clean('wrong')
        with self.assertRaisesRegex(ValueError,'других авторов'):self.clean(plan['confirmation'],False)
        self.delete_posts.assert_not_called();self.delete_topic.assert_not_called()
        self.assertEqual(self.clean(plan['confirmation'])['phase'],'ready')
        self.assertEqual(self.remote[10]['other_ids'],[102]);self.assertEqual(self.remote[14]['other_ids'],[141]);self.assertNotIn(13,self.remote)
        self.assertEqual(self.delete_topic.call_args.args[1],13)
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM forum_posts').fetchone()[0],0)
            self.assertEqual(c.execute('SELECT thread FROM forum_topics WHERE route=?',(self.routes[0],)).fetchone()[0],10)
            rebuild.select_route(c,self.routes[0],self.document)
            self.assertTrue(forum.route_allowed(c,self.routes[0]));self.assertFalse(forum.route_allowed(c,self.routes[1]))
            self.assertEqual(forum._plan(c)[1],self.routes[0])
            with self.assertRaises(ValueError):rebuild.select_route(c,self.routes[1],self.document)
            c.execute("UPDATE forum_topics SET state='ready' WHERE route=?",(self.routes[0],))
            _,desired=forum.inventory(c)
            family,offers=next((family,offers) for (route,family),offers in desired.items() if route==self.routes[0])
            snapshot={key:entry['d'] for key,entry in forum._snapshot(offers).items()}
            c.execute("INSERT INTO forum_posts(route,family,state,root,ids,snapshot) VALUES(?,?,'sent',200,'[200,201]',?)",(self.routes[0],family,s.dump(snapshot)))
            keyboard,signature=forum_actions.markup(family,*forum_actions._personal(c))
            c.execute("INSERT INTO forum_controls(route,family,root,thread,message_id,state,signature) VALUES(?,?,200,10,201,'ready',?)",(self.routes[0],family,'stale'))
            with self.assertRaisesRegex(ValueError,'кнопки'):rebuild.route_snapshot(c,self.routes[0])
            c.execute('UPDATE forum_controls SET signature=?,thread=99',(signature,))
            with self.assertRaisesRegex(ValueError,'кнопки'):rebuild.route_snapshot(c,self.routes[0])
            c.execute('UPDATE forum_controls SET thread=10')
        self.remote[10]['bot_ids']=[200,201]
        verified=rebuild.verify_route(self.path)
        self.assertEqual(verified['completed'],[self.routes[0]]);self.assertEqual(verified['phase'],'ready')
        self.controls.assert_called_once()
        with s.db(self.path) as c:
            self.assertTrue(s.meta(c,'notifications:hold'));self.assertIsNone(forum._plan(c))

    def test_missing_active_topic_and_changed_collection_stop_before_deleting(self):
        value=self.remote.pop(10)
        with self.assertRaisesRegex(ValueError,'активная тема исчезла'):self.prepare()
        self.remote[10]=value
        plan=self.prepare()
        with s.db(self.path) as c:
            q=s.rows(c,'interests')[0];s.save(c,'interests',dict(q,revision='changed'))
        with self.assertRaisesRegex(ValueError,'сверка снова'):self.clean(plan['confirmation'])
        self.delete_posts.assert_not_called();self.delete_topic.assert_not_called()

    def test_new_message_in_archive_refuses_topic_deletion(self):
        plan=self.prepare();self.remote[13]['other_ids'].append(132)
        with self.assertRaisesRegex(ValueError,'Архивная тема изменилась'):self.clean(plan['confirmation'])
        self.delete_topic.assert_not_called();self.assertIn(13,self.remote)
