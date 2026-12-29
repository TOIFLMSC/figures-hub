"""Owner-only settings are never served by StaticFiles or inherited by Codex."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def home():
    return Path(os.getenv('FIGURES_HUB_HOME') or Path(os.getenv('LOCALAPPDATA',Path.home()/'.config'))/'FiguresHub').resolve()


def read(name):
    path=home()/name
    if not path.is_file():
        return {}
    return json.loads(path.read_text('utf-8-sig'))


def write(name,values):
    base=home()
    if base.is_relative_to(Path(__file__).resolve().parent):
        raise ValueError("Папка настроек должна находиться вне репозитория")
    base.mkdir(parents=True,mode=0o700,exist_ok=True)
    with NamedTemporaryFile(dir=base,mode='w',delete=False,encoding='utf8') as f:
        json.dump(values,f)
    os.replace(f.name,base/name)


def load_service():
    """Only public service options. No account files or keys."""
    service=read('service.json')
    os.environ.setdefault('TIRAZH_CODEX','1' if service.get('codex') is True else '0')
    os.environ.setdefault('FIGURES_HUB_ALERTS','1' if service.get('alerts') is True else '0')
    cap=service.get('call_cap')
    if cap is None:
        os.environ.setdefault('FIGURES_HUB_CALL_CAP','unlimited')
    if type(cap) is int and 0<=cap<=10000:
        os.environ.setdefault('FIGURES_HUB_CALL_CAP',str(cap))
    for field,key in (('feed_model','FIGURES_HUB_FEED_MODEL'),('feed_effort','FIGURES_HUB_FEED_EFFORT')):
        if isinstance(service.get(field),str):
            os.environ.setdefault(key,service[field])
def account_presence():
    # Metadata only. The worker still checks credentials before actual execution.
    home_dir=home()
    return dict(telegram=(home_dir/'application.json').is_file() and (home_dir/'reader.session').is_file(),
                bot=(home_dir/'bot.json').is_file(), vk=(home_dir/'vk.json').is_file())


def load():
    load_service()
    values=read('application.json')
    for key in ('API_ID','API_HASH'):
        if values.get(key):
            os.environ.setdefault('TIRAZH_TG_'+key,str(values[key]))
    if not os.getenv('TIRAZH_TG_SESSION'):
        os.environ['TIRAZH_TG_SESSION']=str(home()/'reader.session')
    bot=read('bot.json')
    if bot.get('token') and bot.get('chat'):
        os.environ['TIRAZH_BOT_TOKEN']=bot['token']
        os.environ['TIRAZH_CHAT_ID']=bot['chat']

