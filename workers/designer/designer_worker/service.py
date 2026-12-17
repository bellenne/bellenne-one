import argparse
import getpass
import hashlib
import json
import os
import sys
import threading
from contextlib import closing

import ntsecuritycon
import servicemanager
import win32api
import win32con
import win32security
import win32service
import win32serviceutil

from .engine import Worker, client
from .security import api_url, directory, exclusive, protect, unprotect
from .state import State, dump


def secure_directory(root, operator):
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or root.is_junction():
        raise ValueError("Недопустимый каталог данных")
    acl = win32security.ACL()
    flags = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
    identities = [
        win32security.CreateWellKnownSid(kind, None)
        for kind in (win32security.WinLocalSystemSid, win32security.WinBuiltinAdministratorsSid)
    ]
    with closing(
        win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    ) as handle:
        identities.append(win32security.GetTokenInformation(handle, win32security.TokenUser)[0])
    if operator:
        identities.append(win32security.LookupAccountName(None, operator)[0])
    for sid in identities:
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, flags, ntsecuritycon.FILE_ALL_ACCESS, sid)
    win32security.SetNamedSecurityInfo(
        str(root),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        acl,
        None,
    )


def configure(root, url, mode, account, token):
    url = api_url(url)
    if not token or any(c.isspace() for c in token):
        raise ValueError("Некорректный токен")
    secure_directory(root, account)
    with exclusive(root):
        identity = hashlib.sha256((url + "\n" + mode + "\n" + token).encode()).hexdigest()[:20]
        profile = {
            "url": url,
            "mode": mode,
            "database": f"{mode}-{identity}.sqlite3",
            "secret": protect(token.encode()).hex(),
        }
        target = root / "profile.json"
        if target.exists():
            previous = json.loads(target.read_text(encoding="utf-8"))
            if previous["database"] != profile["database"] and State(root / previous["database"]).pending():
                raise RuntimeError("Сначала завершите восстановление задания")
        temp = root / "profile.tmp"
        temp.write_text(dump(profile), encoding="utf-8")
        os.replace(temp, target)
        State(root / profile["database"]).put(mode=mode)


def launch(stop, ready):
    root = directory()
    with exclusive(root):
        profile = json.loads((root / "profile.json").read_text(encoding="utf-8"))
        token = unprotect(bytes.fromhex(profile["secret"])).decode()
        with client(profile["url"], token) as http:
            state = State(root / profile["database"])
            worker = Worker(state, http, profile["mode"], stop=stop)
            ready(worker)
            worker.run()


class DesignerService(win32serviceutil.ServiceFramework):
    _svc_name_ = "BellenneDesignerWorker"
    _svc_display_name_ = "Bellenne Designer Worker"
    _svc_description_ = "Индекс исходников и диагностика поиска BellenneDesigner"
    _exe_name_ = sys.executable
    _exe_args_ = "-I -m designer_worker.service host"

    def __init__(self, args):
        super().__init__(args)
        self.stop = threading.Event()
        self.worker = None

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=30000)
        self.stop.set()
        if self.worker:
            self.worker.shutdown()

    def SvcShutdown(self):
        self.SvcStop()

    def SvcDoRun(self):
        launch(self.stop, lambda worker: setattr(self, "worker", worker))


def main():
    if sys.argv[1:] == ["host"]:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(DesignerService)
        servicemanager.StartServiceCtrlDispatcher()
    elif sys.argv[1:] == ["console"]:
        launch(threading.Event(), lambda worker: None)
    elif sys.argv[1:2] == ["configure"]:
        parser = argparse.ArgumentParser()
        parser.add_argument("--url", required=True)
        parser.add_argument("--mode", choices=("test", "production"), default="test")
        parser.add_argument("--account", help="Учётная запись службы с доступом на чтение к NAS")
        args = parser.parse_args(sys.argv[2:])
        configure(
            directory(), args.url, args.mode, args.account, getpass.getpass("Токен Designer: ").strip()
        )
        print("Профиль сохранён")
    else:
        return win32serviceutil.HandleCommandLine(
            DesignerService, serviceClassString="designer_worker.service.DesignerService"
        )


if __name__ == "__main__":
    main()
