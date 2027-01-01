"""Conservative text screen for a post that may contain multiple paid options."""
import re

from domain import norm


_OPTION = re.compile(r'\b(?:верси\w*|вариант\w*|комплектаци\w*|набор\w*|комплект\w*|'
                     r'парн\w*|пара|бюст|подставк\w*|бонус\w*|эксклюзив\w*|'
                     r'обычная|расширенная|стандартная|делюкс|красн\w*|черн\w*|бел\w*|'
                     r'син\w*|розов\w*|цвет\w*|version|ver|edition|type|deluxe|standard|'
                     r'regular|bonus|exclusive|dx|ex|summer|winter|red|blue|black|white|'
                     r'pink|green|bundle|set|bust|dress|outfit|variant|color|'
                     r'на выбор|можно выбрать|выбор из|по отдельности|вместе и отдельно|'
                     r'за пару|за двоих|за обе|choose from|available in)\b')
_APPEARANCE = re.compile(
    r'\b(?:подсвет\w*|светодиод\w*|глаз\w*|декал\w*|челк\w*|волос\w*|связыван\w*|'
    r'связанн\w* рук\w*|бос\w*|чулк\w*|колгот\w*|гобелен\w*|открытк\w*|'
    r'сидя|стоя|сидящ\w*|стоящ\w*|поз[аыауе]|плать\w*|наряд\w*|накидк\w*|облик\w*|'
    r'белье|купальник\w*|костюм\w*|пеньюар\w*|шикиши|рубашк\w*|'
    r'transparent|electroplating|eyes?|hair|led|lighting|light up|sitting|seated|standing|'
    r'pose|stockings?|pantyhose|shirt|legs?|base)\b')


def possible(text: str) -> bool:
    """A marker is sufficient to veto an automatic identity match, even when negated."""
    words = norm(text or '')
    return bool(_OPTION.search(words) or _APPEARANCE.search(words))
