"""Local Windows credential for the Figures photo API. No network access."""
import ctypes as ct
import os
from pathlib import Path
import re
import tempfile


def location():
    # Never follow a service-data override into a checkout, web directory or test DB.
    return Path(os.environ['LOCALAPPDATA']) / 'FiguresHub' / 'keys' / 'photo-project.dpapi'


class _Blob(ct.Structure):
    _fields_ = [('size', ct.c_uint32), ('data', ct.c_void_p)]


def _dpapi(data, decrypt=False):
    crypt = ct.WinDLL('crypt32', use_last_error=True)
    free = ct.WinDLL('kernel32').LocalFree
    free.argtypes, free.restype = [ct.c_void_p], ct.c_void_p
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [ct.POINTER(_Blob), *([ct.c_void_p] * 4), ct.c_uint32, ct.POINTER(_Blob)]
    buf = ct.create_string_buffer(data)
    source = _Blob(len(data), ct.addressof(buf))
    output = _Blob()
    try:
        if not operation(ct.byref(source), None, None, None, None, 1, ct.byref(output)):
            raise OSError('Windows user protection failed')
        return ct.string_at(output.data, output.size)
    finally:
        ct.memset(source.data, 0, source.size)
        if output.data:
            ct.memset(output.data, 0, output.size)
            free(output.data)


def validate(value):
    if not re.fullmatch(r'sk-proj-[a-zA-Z0-9_-]{24,500}', value):
        raise ValueError('Expected project API key')
    return value


def save(value):
    raw = validate(value).encode('ascii')
    target = location()
    target.parent.mkdir(parents=True, exist_ok=True)
    if any(p.is_symlink() or p.is_junction() for p in (target.parent.parent, target.parent, target)):
        raise OSError('Unexpected credential location')
    sealed = _dpapi(raw)
    if _dpapi(sealed, True) != raw:
        raise OSError('DPAPI verification failed')
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        path = Path(tmp.name)
    try:
        path.write_bytes(sealed)
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)


def read():
    return validate(_dpapi(location().read_bytes(), True).decode('ascii'))


def main():
    import tkinter as tk
    from tkinter import ttk, messagebox
    root = tk.Tk()
    root.title('Figures Hub · OpenAI API')
    root.resizable(False, False)
    panel = ttk.Frame(root, padding=24)
    panel.pack()
    ttk.Label(panel, text='Ключ для проверки фотографий', font=('Segoe UI', 15, 'bold')).pack(anchor='w')
    ttk.Label(panel, text='Figures Hub   ·   Sol Medium   ·   до $10 в месяц',
              font=('Segoe UI', 10)).pack(anchor='w', pady=(5, 18))
    ttk.Label(panel, text='Ключ проекта OpenAI (sk-proj-…)').pack(anchor='w')
    field = ttk.Entry(panel, show='●', width=53, font=('Segoe UI', 11), exportselection=False)
    field.pack(fill='x', pady=(5, 12), ipady=4)
    status = tk.StringVar(value='Ключ хранится под защитой Windows для текущего пользователя.\nСохранение не отправляет фотографии и не расходует бюджет.')
    ttk.Label(panel, textvariable=status, wraplength=455, justify='left').pack(anchor='w', pady=(0, 16))

    def submit(event=None):
        try:
            value = validate(field.get().strip())
            if location().exists() and not messagebox.askyesno('Figures Hub', 'Заменить сохранённый ключ проекта?', parent=root):
                return
            save(value)
        except ValueError:
            status.set('Нужен ключ проекта с префиксом sk-proj-. Проверьте вставку.')
            return
        except OSError:
            status.set('Windows не удалось сохранить ключ. Проверьте доступ к профилю.')
            return
        finally:
            field.delete(0, 'end')
        field.configure(state='disabled')
        root.unbind('<Return>')
        button.configure(text='Готово', command=root.destroy)
        status.set('Ключ сохранён в Windows. Можно закрыть окно.\nДоступ к моделям проверяется отдельно.')

    button = ttk.Button(panel, text='Сохранить ключ', command=submit)
    button.pack(anchor='e')
    root.bind('<Return>', submit)
    root.bind('<Escape>', lambda event: root.destroy())
    root.update_idletasks()
    root.geometry(f'+{max(0,(root.winfo_screenwidth()-root.winfo_width())//2)}+{max(0,(root.winfo_screenheight()-root.winfo_height())//2)}')
    root.attributes('-topmost', True)
    root.after(1200, lambda: root.attributes('-topmost', False))
    field.focus_set()
    root.mainloop()


if __name__ == '__main__':
    main()
