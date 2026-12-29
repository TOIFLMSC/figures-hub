"""Run against a fresh local server. Pass --suite for the legacy Chrome scripts."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

import uvicorn

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def run(folder):
    os.environ.update(FIGURES_HUB_HOME=str(folder),TIRAZH_DATA=str(folder),TIRAZH_CODEX='0',
        FIGURES_HUB_ALERTS='0',TIRAZH_TG_SESSION='',TIRAZH_TG_API_ID='',TIRAZH_TG_API_HASH='',
        TIRAZH_BOT_TOKEN='',TIRAZH_CHAT_ID='')
    import app
    import worker
    from test_repost_priority import fixture
    path=fixture(folder)
    (folder/'data').mkdir()
    # The real profile has no workers. Only process local demo tasks.
    practice=worker.Worker(path.with_name('practice.sqlite'),True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        url=f'http://127.0.0.1:{listener.getsockname()[1]}/'
        server=uvicorn.Server(uvicorn.Config(app.create_app(folder,background=False),
            access_log=False,log_level='warning',ws='none'))
        thread=Thread(target=server.run,kwargs={'sockets':[listener]},daemon=True)
        thread.start()
        try:
            while not server.started:
                if not thread.is_alive():raise RuntimeError('Server failed')
                time.sleep(.05)
            practice.thread.start()
            scripts=['reposts']
            if '--suite' in sys.argv:
                scripts.extend(['browser','flows','gallery','interests','estimate','journal'])
            for script in scripts:
                source=ROOT/'tests'/(script+'.cjs')
                # Legacy scripts hard-code the owner's local port. Use a temporary copy.
                target=folder/source.name
                target.write_text(source.read_text('utf8').replace('http://127.0.0.1:8787/',url),'utf8')
                result=subprocess.run([shutil.which('node'),str(target)],cwd=folder,capture_output=True,timeout=100,
                    env=dict(os.environ,FH_REPOST_TEST_URL=url,PRACTICE='1'),
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                print(result.stdout.decode('utf8'),result.stderr.decode('utf8'),flush=True)
                result.check_returncode()
        finally:
            practice.stop.set()
            if practice.thread.is_alive():practice.thread.join(5)
            server.should_exit=True
            thread.join(10)


if __name__=='__main__':
    with TemporaryDirectory() as tmp:run(Path(tmp))
