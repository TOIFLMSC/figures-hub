from unittest import TestCase

import nsfw_review_learning as learning


def row(number,character,franchise,maker,decision,url=None,variant='',reason=''):
    item=dict(name=character,character=character,franchise=franchise,maker=maker,variant=variant,
              url=url or f'https://shop.example/{number}',evidence='Описание статуи',tags=[],nsfw_reason='Требуется сверка')
    return dict(id=number,state=decision,item=item,reason=reason)


class CategoryLearningTests(TestCase):
    def test_related_variants_are_held_out_together_and_labels_never_enter_vector(self):
        a=row(1,'Hero','Story','Studio','excluded',variant='A',reason='Owner label')
        b=row(2,'Hero','Story','Studio','excluded',variant='B')
        other=row(3,'Other','Another','Else','adult')
        groups=learning.groups([a,b,other])
        self.assertEqual(groups[1],groups[2]);self.assertNotEqual(groups[1],groups[3])
        self.assertEqual(learning.text_vector(a,True),learning.text_vector({**a,'state':'adult','reason':'Different owner label'},True))
        result=learning.evaluate([a,b,other],True)
        self.assertEqual(result['groups'],2)
        self.assertEqual(result['conservative']['covered'],0)

    def test_relevant_examples_keep_positive_labels_despite_more_exclusions(self):
        rows=[row(i,f'Character {i}',f'Title {i}','Studio','excluded') for i in range(1,9)]
        rows[0]=row(1,'Apollonia','Unique Story','Studio','excluded')
        rows.append(row(9,'Adult example','Different Title','Other studio','adult'))
        selected=learning.relevant_examples(rows,[{'text':'Apollonia Unique Story Studio'}],4)
        self.assertEqual(len(selected),4)
        self.assertEqual({item['state'] for item in selected},{'adult','excluded'})
        self.assertIn(1,{item['id'] for item in selected})
