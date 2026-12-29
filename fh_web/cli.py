"""Interactive local setup and isolated listener. No secret arguments or HTTP setup."""

import argparse
import getpass
import os
from pathlib import Path
import secrets
import sys
import time
import warnings

from cryptography.fernet import Fernet
import pyotp
import qrcode
import uvicorn

from .portal import HOST, Portal
from .protection import Owner

ROOT = Path(__file__).resolve().parents[1]


def owner_store(directory, setup):
    directory = directory.resolve()
    if directory.is_relative_to(ROOT):
        raise ValueError
    if setup:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "auth.sqlite"
    keys = [directory / "totp.key", directory / "pin.key"]
    if setup and not path.exists() and not any(key.exists() for key in keys):
        for key in keys:
            fd = os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(Fernet.generate_key())
    if any(p.is_symlink() for p in [*keys, path]):
        raise ValueError
    owner = Owner(path, *(p.read_bytes() for p in keys))
    if setup and not path.exists():
        owner.initialize()
    return owner


def setup(owner):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError
    warnings.simplefilter("error", getpass.GetPassWarning)
    previous = None
    if owner.configured():
        print("После смены защиты все устройства выйдут из Figures Hub.")
        previous = {
            "password": getpass.getpass("Текущий пароль: "),
            "pin": getpass.getpass("Текущий PIN: "),
        }
    data = {"login": input("Логин: ").strip(), "password": getpass.getpass("Пароль от 14 символов: ")}
    if not secrets.compare_digest(data["password"].encode(), getpass.getpass("Повторите пароль: ").encode()):
        raise ValueError
    data["pin"] = getpass.getpass("PIN из 6 цифр: ")
    if data["pin"] != getpass.getpass("Повторите PIN: "):
        raise ValueError
    secret = pyotp.random_base32()
    uri = pyotp.TOTP(secret).provisioning_uri(name=HOST, issuer_name="Figures Hub")
    qr = qrcode.QRCode(border=4)
    qr.add_data(uri)
    expires = time.monotonic() + 600
    print("Отсканируйте QR в Google Authenticator. На подтверждение есть 10 минут.")
    qr.print_ascii(tty=True)
    if previous:
        previous["code"] = getpass.getpass("Текущий код прежней записи или резервный код: ").strip()
    data["code"] = getpass.getpass("Код новой записи: ").strip()
    codes = owner.enroll(secret, data, previous=previous, expires=expires)
    print("Сохраните одноразовые резервные коды в менеджере паролей. Повторного показа нет.")
    print(*codes, sep="\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("setup", "serve", "revoke-all"))
    args = parser.parse_args()
    try:
        owner = owner_store(Path(os.environ["FH_WEB_PRIVATE"]), args.action == "setup")
        if args.action == "setup":
            setup(owner)
        elif args.action == "revoke-all":
            owner.revoke_all()
        else:
            if not owner.configured():
                raise ValueError
            folder = Path(os.getenv("TIRAZH_DATA", ROOT / "data"))
            from .hub import Hub, OPTIONAL
            path = folder / "personal.sqlite"
            permissions = frozenset(os.getenv("FH_WEB_PERMISSIONS", "").split())
            if permissions != OPTIONAL.keys() | {"write"}:
                raise ValueError("The full application profile must be approved explicitly")
            from private_config import load_service
            load_service()
            from contextlib import closing
            with closing(Hub(path, permissions)) as hub:
                hub.prime_library()
                uvicorn.run(Portal(owner, path, hub=hub), host="127.0.0.1", port=19453,
                            workers=1, lifespan="off", proxy_headers=False, access_log=False,
                            ws="none", log_level="critical", server_header=False)
    except (Exception, KeyboardInterrupt):
        sys.exit("Операция прервана. Проверьте параметры, доступ к хранилищу и подтверждение.")


if __name__ == "__main__":
    main()
