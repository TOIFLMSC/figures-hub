from unittest import TestCase
from domain import score


class CharacterMatchingTests(TestCase):
    def test_short_alias_and_title(self):
        q=dict(query='Юзу',kind='Персонаж',aliases=['Yuzu'])
        self.assertEqual(score(q,dict(character='Yamai Yuzuru',name='Yamai Yuzuru',franchise='Date A Live')),0)
        self.assertGreaterEqual(score(q,dict(character='Yuzu',name='Yuzu Before the Swim',franchise='')),100)
        q=dict(query='Чиса',kind='Персонаж',aliases=['Chisa','Chisa Kuchiba'],franchise='Wuthering Waves')
        self.assertEqual(score(q,dict(character='Chisato Nishikigi',name='Chisato',franchise='Lycoris Recoil')),0)
        self.assertEqual(score(q,dict(character='Chisa Kotegawa',name='Chisa',franchise='Grand Blue')),0)
        self.assertGreaterEqual(score(q,dict(character='Chisa',name='Chisa',franchise='Wuthering Waves (鸣潮)')),100)
        self.assertGreater(score(q,dict(character='Chisa Kuchibaa',name='Chisa Kuchibaa',franchise='Wuthering Waves')),0)

    def test_full_name_requires_matching_known_franchise(self):
        q=dict(query='Same Name',kind='Персонаж',aliases=['Same Name'],franchise='Original Story / オリジナル')
        self.assertEqual(score(q,dict(character='Same Name',name='Same Name',franchise='Other Story')),0)
        self.assertEqual(score(q,dict(character='Same Name',name='Same Name',franchise='Другой тайтл')),0)
        self.assertGreaterEqual(score(q,dict(character='Same Name',name='Same Name',franchise='オリジナル')),100)

    def test_exact_aliases_for_similar_short_character_names(self):
        q=dict(query='Рури Чан',kind='Персонаж',aliases=['Ruri-chan'],franchise='Mousou Tights',strict_character_aliases=True)
        self.assertEqual(score(q,dict(character='Rin-chan',name='Rin-chan Figure',franchise='')),0)
        self.assertGreaterEqual(score(q,dict(character='Ruri-chan',name='Mousou Tights.44: Ruri-chan',franchise='Mousou Tights')),100)
