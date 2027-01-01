from copy import deepcopy
from unittest import TestCase

from domain import digest
import local_extract
import variant_prices


POST = """Предзаказ открыт Cedar 1:6 Mira

В одежде
Полная стоимость: 24500 рублей

В одежде + голое тело
Полная стоимость: 31900 рублей

Доставка из Тайваня
Высота: 28 см
Персонаж: Мира / Mira
Источник: Nightfall
Производитель: Cedar
Тираж: TBD
Примерная дата релиза: первый квартал 2027
Стоимость на момент публикации!
Доплата — по курсу на момент релиза.
Доставка в РФ и по РФ оплачивается отдельно!"""
EXPECTED = {'В одежде': 24500, 'В одежде + голое тело': 31900}
URL = 'https://t.me/example_store/72'
SOURCE = URL.rsplit('/', 1)[0]


def anchor(**fields):
    return dict(dict(url=URL, source_url=SOURCE, source_fingerprint=digest(POST), name='Mira 1/6 — в одежде',
                     model_family='Mira 1/6', character='Мира', maker='Cedar', franchise='Nightfall',
                     scale='1/6', height_cm=28, status='preorder', currency='RUB', price=24500,
                     deposit=None, variant='В одежде', photo_scope='shared', nsfw=True, nsfw_status='adult',
                     evidence='Доставка из Тайваня', shop_id=1, vendor='Shop'), **fields)


class VariantPricesTests(TestCase):
    def test_one_publication_with_two_clothing_options(self):
        self.assertEqual(variant_prices.parse(POST), EXPECTED)
        self.assertEqual(variant_prices.resolve(EXPECTED, 24500.0, 'RUB'), 'В одежде')
        self.assertEqual(variant_prices.resolve(EXPECTED, 31900, 'RUB'), 'В одежде + голое тело')

    def test_full_price_only_and_original_labels(self):
        text = POST.replace('В одежде\n', 'Обычная версия\nДепозит: 8 200 ₽\n').replace(
            'Полная стоимость: 24500 рублей', 'Полная цена: 24\u00a0500 руб.').replace(
            'В одежде + голое тело', 'Версия с DLC').replace(
            'Полная стоимость: 31900 рублей', 'Аванс: 9 800 RUB\nПолная стоимость — 31\u202f900 ₽')
        table = variant_prices.parse(text)
        self.assertEqual(table, {'Обычная версия': 24500, 'Версия с DLC': 31900})
        self.assertEqual(variant_prices.resolve(table, 8200, 'RUB'), '')
        self.assertEqual(variant_prices.resolve(table, 9800, 'RUB'), '')

    def test_equal_prices_are_ambiguous_only_at_resolution(self):
        table = variant_prices.parse(POST.replace('31900', '24500'))
        self.assertEqual(table, {'В одежде': 24500, 'В одежде + голое тело': 24500})
        self.assertEqual(variant_prices.resolve(table, 24500, 'RUB'), '')
        for price in (None, '24500', 24500.01, True, 0, -1, float('nan'), float('inf')):
            self.assertEqual(variant_prices.resolve(EXPECTED, price, 'RUB'), '')
        for currency in ('JPY', 'USD', 'CNY', 'EUR', '', None):
            self.assertEqual(variant_prices.resolve(EXPECTED, 24500, currency), '')

    def test_ambiguous_or_incomplete_blocks_veto_the_entire_post(self):
        for label in ('Доставка из Китая', 'Сменная голова отдельно', 'Бонус за предзаказ', 'Скидка',
                      'Другой персонаж', 'В одежде', 'В одежде или без неё', 'Цена за одну фигурку',
                      'Миниатюра другого персонажа', 'DLC отдельно', 'Комплект из двух фигурок'):
            with self.subTest(label=label):
                self.assertEqual(variant_prices.parse(POST.replace('В одежде + голое тело', label)), {})
        for price in ('Депозит: 31900 рублей', 'Доставка: 31900 ₽', 'Доплата: 31900 рублей',
                      'Цена: 31900 ₽', 'Полная стоимость: 31900 CNY', 'Полная стоимость: 31900 рублей / 320 USD',
                      'Полная стоимость: 31900', 'Полная стоимость: от 31900 ₽', 'Полная стоимость: 31900 ₽ + доставка',
                      'Полная стоимость: 31900 ₽ или 32900 ₽', 'Полная стоимость: 31900,50 ₽',
                      'Полная стоимость: 31 90 0 ₽', 'Полная стоимость: 0 ₽', 'Полная стоимость: по запросу',
                      'Депозит: 32100 ₽\nПолная стоимость: 31900 ₽', 'Аванс: 1000 CNY\nПолная стоимость: 31900 ₽',
                      'Депозит: 1000 ₽\nДепозит: 900 ₽\nПолная стоимость: 31900 ₽',
                      'Полная стоимость: 31900 ₽\nПолная стоимость: 32000 ₽'):
            with self.subTest(price=price):
                self.assertEqual(variant_prices.parse(POST.replace('Полная стоимость: 31900 рублей', price)), {})

    def test_other_posts_or_unmatched_terms_do_not_leak_into_a_table(self):
        for extra in ('Персонаж: Другой', 'Источник: Another', 'Производитель: Other', 'Артикул: 1234\nАртикул: 1235',
                      'Предзаказ открыт Birch 1:7 Other', 'Цена по акции 9999 ₽', 'Версия C',
                      'Цена за комплект: 53000 ₽', 'Доставка из Китая', 'Доставка: 1000 рублей',
                      'Полная стоимость: 15000 рублей', 'Предзаказ закрыт', 'Скидка: 500 ₽', 'Третий вариант по запросу'):
            with self.subTest(extra=extra):
                self.assertEqual(variant_prices.parse(POST+'\n'+extra), {})
                self.assertEqual(variant_prices.parse(POST.replace('В одежде + голое тело', extra+'\nВ одежде + голое тело')), {})
        for text in ('', POST+'\n'+POST, POST.replace('Мира / Mira', 'Мира и Лина'),
                     POST.replace('Мира / Mira', 'Mira / Lina'), POST.replace('Источник: Nightfall', 'Источник:'),
                     POST.replace('Персонаж: Мира / Mira', 'Персонаж: Лина / Lina'),
                     POST.replace('Производитель: Cedar', 'Производитель: Birch'),
                     POST.replace('Доставка из Тайваня', 'Масштаб: 1/7'),
                     POST.replace('В одежде + голое тело\nПолная стоимость: 31900 рублей', '')):
            self.assertEqual(variant_prices.parse(text), {})

    def test_metadata_and_seller_notes_cannot_hide_another_offer(self):
        for line in ('Тираж: 100, полная стоимость 22500 рублей', 'Артикул: 01234 / 01235',
                     'Размер: 23 см, доставка 3000 ₽', 'Релиз: другой персонаж',
                     'Производитель: Other', 'Доставка из Китая', 'Источник: другой товар'):
            with self.subTest(line=line):
                self.assertEqual(variant_prices.parse(POST.replace('В одежде + голое тело',
                                                                  line+'\nВ одежде + голое тело')), {})
        self.assertEqual(variant_prices.parse(POST.replace('Тираж: TBD', 'Тираж: цена 25 000 ₽')), {})
        self.assertEqual(variant_prices.parse(POST.replace('В одежде\n', 'В одежде\nТираж: 100\n')), {})
        self.assertEqual(variant_prices.parse(POST.replace('Mira\n\n', 'Mira: Queen\n\n')), {})
        self.assertEqual(variant_prices.parse(POST.replace('31900', '9'*5000)), {})

    def test_coded_variants_with_their_own_quotes(self):
        text = POST.replace('В одежде + голое тело', 'Версия B').replace('В одежде', 'Версия A')
        self.assertEqual(variant_prices.parse(text), {'Версия A': 24500, 'Версия B': 31900})
        self.assertEqual(variant_prices.parse(text.replace('Версия B', 'Версия А')), {})

    def test_dimension_in_the_scale_field_does_not_override_the_heading_scale(self):
        self.assertEqual(variant_prices.parse(POST.replace('Высота: 28 см', 'Масштаб: 36,2 см')), EXPECTED)

    def test_seller_footer_and_parenthesized_variant_preserve_the_original_title(self):
        text = POST.replace('Доставка в РФ', 'Поможем найти желаемую вами фигурку\n\nДоставка в РФ')
        text += '\n\nДля оформления заказа и по прочим вопросам писать в ВК 💬\n\n#предзаказ'
        post = dict(url=URL, source=SOURCE, text=text)
        first = anchor(name='Mira 1/6 (в одежде)', source_fingerprint=digest(text))
        second = anchor(name='Mira 1/6 (в одежде + дополнительное тело)', source_fingerprint=digest(text),
                        variant='В одежде + дополнительное тело', price=31900)
        self.assertEqual(variant_prices.parse(text), EXPECTED)
        self.assertTrue(variant_prices.matches(text, first))
        self.assertTrue(variant_prices.matches(text, second))
        self.assertTrue(local_extract.offer_coverage(post, [first, second])['verified_variants'])
        self.assertEqual(local_extract.versioned_preorder(post, first)[0], first)

    def test_single_variant_explicit_in_the_heading(self):
        text = """Предзаказ открыт Cedar Studio 1:6 Bunny Girl 7Z
Депозит: 9200 рублей
Полная стоимость: 22900 рублей
Депозит входит в полную стоимость
Доставка из Китая
Высота: 17 см
Персонаж: 7Z
Источник: Moonlight
Производитель: Cedar Studio"""
        self.assertTrue(variant_prices.single(text, 'Bunny Girl', 22900, 9200))
        other = text.replace('Bunny Girl 7Z', 'Nightfall Mira: Queen').replace('Персонаж: 7Z', 'Персонаж: Mira')
        self.assertTrue(variant_prices.single(other, 'Queen', 22900.0, 9200.0))
        self.assertFalse(variant_prices.single(other, 'Mira', 22900, 9200))
        for label in ('Bunny', 'Girl', '7Z', 'Cedar Studio', 'Разные варианты', '', None):
            self.assertFalse(variant_prices.single(text, label, 22900, 9200))
        for price, deposit in ((9200, 9200), (22900, None), (22900, 9000), (None, 9200)):
            self.assertFalse(variant_prices.single(text, 'Bunny Girl', price, deposit))
        for change in ('Bunny Girl 7Z и Mira', 'Bunny Girl 7Z на выбор', 'Разные варианты 7Z',
                       'Bunny Girl 7Z / Queen', 'Bunny Girl 7Z: Queen', 'Bunny Girl 7Z + сменное тело'):
            self.assertFalse(variant_prices.single(text.replace('Bunny Girl 7Z', change), 'Bunny Girl', 22900, 9200))
        self.assertFalse(variant_prices.single(text+'\nПолная стоимость: 22900 рублей', 'Bunny Girl', 22900, 9200))
        self.assertFalse(variant_prices.single(POST, 'В одежде', 24500, None))
        self.assertFalse(variant_prices.single(other.replace('Mira: Queen', 'Mira: Queen: Queen'),
                                              'Queen', 22900, 9200))
        self.assertFalse(variant_prices.single(other.replace('Mira: Queen', 'Mira: Queen\nВерсия A'),
                                              'Версия A', 22900, 9200))

    def test_exact_model_and_explicit_aliases(self):
        self.assertTrue(variant_prices.matches(POST, anchor()))
        self.assertTrue(variant_prices.matches(POST, anchor(name='Мира', character='Мира / Mira',
                                                            franchise='Ночь / Nightfall', model_family='',
                                                            variant='', source_fingerprint='', price=None)))
        self.assertTrue(variant_prices.equivalent('В одежде + голое тело', 'в одежде+дополнительное тело'))
        self.assertFalse(variant_prices.equivalent('В одежде + голое тело', 'В одежде'))
        self.assertFalse(variant_prices.equivalent('В одежде + голое тело', 'В одежде + сменное тело'))
        for change in (dict(maker='Other'), dict(scale='1/7'), dict(height_cm=27), dict(franchise='Other'),
                       dict(character='Лина / Mira'), dict(name='Mira 1/6 — без одежды'),
                       dict(name='Mira 1/6 — в одежде', model_family='Other'), dict(name='Mira 1/7'),
                       dict(name='Mira 1/6 — в одежде', character='Another')):
            with self.subTest(change=change):
                self.assertFalse(variant_prices.matches(POST, anchor(**change)))

    def test_coverage_and_recovery_for_a_current_single_offer(self):
        post = dict(url=URL, source=SOURCE, text=POST)
        for original in (anchor(), anchor(name='Mira 1/6', variant='', photo_scope='')):
            with self.subTest(variant=original['variant']):
                report = local_extract.offer_coverage(post, [original])
                self.assertEqual(report['variant_prices'], EXPECTED)
                self.assertFalse(report['complete'])
                items = [deepcopy(original)]
                local_extract.recover_quotes({URL: post}, items)
                self.assertEqual(len(items), 2)
                self.assertEqual(items[0]['variant'], 'В одежде')
                self.assertEqual(items[0]['nsfw_status'], 'adult')
                self.assertEqual(items[1]['variant'], 'В одежде + голое тело')
                self.assertEqual(items[1]['price'], 31900)
                self.assertEqual(items[1]['nsfw_status'], 'review')
                self.assertFalse(items[1]['nsfw'])
                self.assertEqual(items[1]['photo_scope'], 'shared')
                self.assertIn('Доставка из Тайваня', items[1]['evidence'])
                self.assertEqual(items[1]['source_fingerprint'], original['source_fingerprint'])
                report = local_extract.offer_coverage(post, items)
                self.assertTrue(report['complete'])
                self.assertTrue(report['verified_variants'])
                self.assertEqual(report['variant_prices'], EXPECTED)
                before = deepcopy(items)
                local_extract.recover_quotes({URL: post}, items)
                self.assertEqual(items, before)

    def test_conflicting_facts_do_not_seed_a_new_offer(self):
        post = dict(url=URL, source=SOURCE, text=POST)
        for change in (dict(source_fingerprint=''), dict(source_fingerprint='old'), dict(source_url='https://t.me/other'),
                       dict(height_cm=20), dict(currency='CNY'), dict(price=31900), dict(price=1), dict(deposit=5000),
                       dict(variant='Без одежды'), dict(maker='Another'), dict(character='Another'),
                       dict(franchise='Other'), dict(name='Mira 1/6 — в одежде', variant='В одежде + голое тело'),
                       dict(evidence='Доставка из Китая'), dict(status='stock'), dict(identity_ambiguous=True),
                       dict(nsfw_status='excluded'), dict(source_superseded=True), dict(preorder_bonus='Gift'),
                       dict(evidence='Полная стоимость 31 900 рублей'), dict(evidence='Депозит 24500 рублей'),
                       dict(evidence='Доставка из Китая и из Тайваня'), dict(evidence='Персонажу 17 лет'),
                       dict(source_text='edited'), dict(photo_scope='assigned'), dict(source_restricted=True),
                       dict(tags=['Бонус за предзаказ: открытка']), dict(name='Mira 1/6 (в одежде + голое тело)',
                                                                      variant='')):
            with self.subTest(change=change):
                items = [anchor(**change)]
                before = deepcopy(items)
                local_extract.recover_quotes({URL: post}, items)
                self.assertEqual(before, items)
                self.assertFalse(local_extract.offer_coverage(post, items)['complete'])

    def test_duplicate_and_rejected_offers_cannot_establish_coverage(self):
        post = dict(url=URL, source=SOURCE, text=POST)
        one, two = anchor(), anchor(name='Mira 1/6 — В одежде + дополнительное тело',
                                    variant='В одежде + дополнительное тело', price=31900)
        self.assertTrue(local_extract.offer_coverage(post, [one, two])['complete'])
        for rows in ([one, one], [one, two, one], [one, dict(two, price=24500)],
                     [one, dict(two, vendor='Other')], [one, dict(two, shop_id=2)]):
            self.assertFalse(local_extract.offer_coverage(post, rows)['complete'])
            self.assertFalse(local_extract._recover_versions(post, rows))
        self.assertFalse(local_extract.offer_coverage(post, [one, two], rejected=[dict(one, character='Other')])['complete'])

    def test_empty_variant_can_be_filled_only_when_the_heading_agrees(self):
        post = dict(url=URL, source=SOURCE, text=POST)
        item = anchor(name='Mira 1/6 (в одежде)', variant='')
        versions = local_extract.versioned_preorder(post, item)
        self.assertEqual([v['variant'] for v in versions], list(EXPECTED))
        self.assertEqual(versions[0]['name'], item['name'])

    def test_legacy_suffix_requires_the_exact_unique_price(self):
        legacy = anchor(name='Mira (В одежде + голое тело)', variant='', source_fingerprint='',
                        model_family='', evidence='Другая комплектация — 31900 ₽.')
        self.assertFalse(variant_prices.matches(POST, legacy))
        self.assertFalse(variant_prices.matches(POST, dict(legacy, currency='CNY', price=31900)))
        self.assertFalse(variant_prices.matches(POST.replace('24500', '31900'), dict(legacy, price=31900)))
        self.assertTrue(variant_prices.matches(POST, dict(legacy, name='Mira (В одежде)')))
        self.assertTrue(variant_prices.matches(POST, dict(legacy, price=31900, evidence='Другая комплектация — 24500 ₽.')))
        self.assertFalse(variant_prices.matches(POST, dict(legacy, name='Mira — В одежде + дополнительное тело')))

    def test_evidence_cannot_claim_the_other_variant_for_the_current_price(self):
        post = dict(url=URL, source=SOURCE, text=POST)
        for evidence in ('В одежде + голое тело. Полная стоимость 24500 рублей.',
                         'В одежде + дополнительное тело — 24500 ₽.', 'Сохранено. В одежде + голое тело.',
                         'Без одежды.', 'В одежде с дополнительным телом.', 'В одежде с голым телом.',
                         'В одежде + сменное тело.', 'Голое тело.', 'Обнажённая версия.',
                         'В одежде, но с дополнительным телом.', 'Комплектация с обнажённым телом.'):
            with self.subTest(evidence=evidence):
                item = anchor(evidence=evidence)
                self.assertFalse(local_extract.versioned_preorder(post, item))
                self.assertFalse(variant_prices.matches(POST, dict(item, variant='', name='Mira')))
        item = anchor(evidence='В одежде. Полная стоимость 24500 рублей.')
        self.assertTrue(local_extract.versioned_preorder(post, item))

    def test_complete_clothed_quote_with_delivery_and_no_deposit(self):
        text = POST.replace('24500', '27315')
        item = anchor(price=27315, source_fingerprint=digest(text),
                      evidence='Полная стоимость комплектации в одежде 27315 ₽. Депозит не указан. '
                               'Высота 28 см, масштаб 1/6. Доставка из Тайваня оплачивается отдельно. '
                               'Плановый релиз в I квартале 2027 года.')
        self.assertTrue(variant_prices.matches(text, item))
        versions = local_extract.versioned_preorder(dict(url=URL, source=SOURCE, text=text), item)
        self.assertEqual(versions[0], item)
        self.assertEqual(versions[1]['price'], 31900)

    def test_no_extra_options_in_current_or_legacy_evidence_or_tags(self):
        post = dict(url=URL, source=SOURCE, text=POST)
        for phrase in ('В одежде + второе тело.', 'С двумя телами.', 'В одежде + сменная голова.',
                       'В одежде + детали.', 'В одежде + голое тело + вторая голова.',
                       'Другой вариант.', 'Вариант с юбкой.', 'Другая поза.', 'С подсветкой.',
                       'Бюст отдельно.', 'В одежде с подставкой.', 'Две версии.', 'Тела на выбор.'):
            with self.subTest(phrase=phrase):
                for fields in (dict(evidence=phrase), dict(tags=[phrase])):
                    self.assertFalse(local_extract.versioned_preorder(post, anchor(**fields)))
                    legacy = anchor(name='Mira', variant='', source_fingerprint='', model_family='',
                                    evidence='Другая комплектация — 31900 ₽.')
                    if 'evidence' in fields:
                        fields['evidence'] += ' '+legacy['evidence']
                    self.assertFalse(variant_prices.matches(POST, legacy | fields))
        exact = anchor(name='Mira 1/6 (В одежде + голое тело)', variant='В одежде + голое тело',
                       price=31900, evidence='В одежде + голое тело. Полная стоимость 31900 ₽.')
        self.assertTrue(local_extract.versioned_preorder(post, exact))
        self.assertFalse(local_extract.versioned_preorder(post, dict(exact, tags=['сменная голова'])))
