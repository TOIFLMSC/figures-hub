from unittest import TestCase
from types import SimpleNamespace
import related_review as rr


class RelatedTests(TestCase):
    def test_unscored_neighbor_and_sibling_are_part_of_the_same_unit(self):
        membership=dict(a='A',b='B',c='B',d='C',e='C',f='F',g='G')
        specs=[dict(id=i,keys=list(i)) for i in ('ab','cd','ex','fg')]
        self.assertEqual(list(rr.components(specs,membership)),[
            (['ab','cd','ex'],['A','B','C'],list('abcde')),(['fg'],['F','G'],list('fg'))])

    def test_all_relations_require_a_complete_set(self):
        base=dict(maker='Studio',franchise='Story',price=20,currency='RUB',url='https://t.me/shop/123',
                  source_fingerprint='fp',scale='1/6',vendor='Shop',variant='')
        a,b=[dict(base,name=name,character=name) for name in ('Alice','Bella')]
        pair=dict(base,name='Alice & Bella',character='Alice, Bella',variant='Парный набор',price=35)
        groups=[SimpleNamespace(key=k,family=k,offers=[d]) for k,d in zip('abc',[a,b,pair])]
        self.assertEqual(rr.structure(groups),('set',[['a'],['b'],['c']]))
        self.assertIsNone(rr.structure(groups[:2]))
        pair['price']=10
        self.assertIsNone(rr.structure(groups))
        pair['price']=35
        groups[0].offers.append(dict(a,price=21))
        self.assertIsNone(rr.structure(groups))

    def test_terms_remain_separate_even_for_equal_prices(self):
        a=dict(name='Alice',price=1200,deposit=100,vendor='Shop',variant='A')
        rows=[rr.offer(d,['1','2','1']) for d in [a,dict(a,variant='B')]]
        self.assertEqual([r['variant'] for r in rows],['A','B'])
        self.assertEqual(rows[1]['files'],['1','2'])
        self.assertEqual(rows[1]['deposit'],100)

    def test_untagged_pair_requires_identical_article_and_both_members(self):
        base=dict(maker='Studio',franchise='Story',price=20,deposit=5,currency='RUB',url='https://t.me/shop/123',
                  source_fingerprint='fp',scale='1/6',vendor='Shop',shop_id=1,status='preorder',
                  photo_scope='shared',evidence='Артикул 77889')
        a,b=[dict(base,name=name+' — версия '+code,character=name,variant=f'Версия {code}, {name}')
             for code,name in [('A','Alice'),('B','Bella')]]
        pair=dict(base,name='Alice & Bella',character='Alice, Bella',variant='Двойной комплект, версии A и B',price=35)
        self.assertIs(rr.shared.coded_article_set([a,b,pair]),pair)
        for x,y in [('Carol','Diana'),('Bella','Alice')]:
            altered=dict(pair,variant=f'Набор из двух экшн-фигурок, {x} в версии A и {y} в версии B')
            self.assertIsNone(rr.shared.coded_article_set([a,b,altered]))
        for change in (dict(evidence='Артикул 77777'),dict(name='Bella — версия A',variant='Версия A, Bella'),
                       dict(character='Carol'),dict(price=55),dict(deposit=None),dict(scale='1/4')):
            self.assertIsNone(rr.shared.coded_article_set([a,dict(b,**change),pair]))
