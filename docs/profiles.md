# Одновременные профили

Экспериментальный режим. Сначала обнови установку из этой ветки через `./enable.sh --update` и убедись, что основной туннель включён в режиме `--shared`. Сохрани работу до обновления. Настройки и учётные данные основного профиля автоматически не копируются. Ниже два примера адресов. Замени их на работающие SOCKS5.

```bash
yapt profile create work --proxy 127.0.0.1:1080
yapt profile create personal --proxy 127.0.0.1:1081 --tcp-only
yapt profile start work
yapt profile start personal
yapt profile list
yapt --profile work doctor --deep
yapt --profile personal doctor --deep
yapt --profile work run -- curl -fsS https://api.ipify.org
yapt --profile personal run -- curl -fsS https://api.ipify.org
```

- Приложению можно передать любые аргументы после `run --`. Без явного `--profile` работают основные настройки. Лаунчеры в обычной оболочке используют основной туннель. Неизвестное имя и выключенный профиль приводят к ошибке.
- Каждый профиль получает собственные localhost, сетевые правила, процессы, IPC, временные файлы и домашний каталог в `~/.local/share/yapt/profiles/ИМЯ/home`. Профили работают от одного Linux-пользователя и видят его обычные файлы, в том числе через абсолютные пути. Это не граница доверия для файлов и секретов.
- При создании копируются настройки DNS и при необходимости сертификат CA. UDP по умолчанию использует адрес указанного прокси. Можно задать `--udp-relay IP:PORT` или `--tcp-only`. Для переключения работающего профиля служит `yapt --profile work proxy set 127.0.0.1:1082`.
- Используй имена из 1–16 строчных латинских букв и цифр, начиная с буквы. Имя `default` зарезервировано. Есть 63 номера для распределения адресов. Реальное число одновременных сессий зависит от ресурсов и доступности сетевых диапазонов.
- Изменения конфигурации требуют sudo. Включай профили через `profile start` вручную после перезагрузки, обновления или общего отключения. Остановка одного профиля завершает его процессы. `./disable.sh` останавливает все профили.
- `yapt --profile work status --json` проверяет локальные службы профиля и пропускает общие лаунчеры. Проверь их отдельно через `yapt list`. Команда `yapt --profile work session stop` завершает процессы только этой сессии. Если сеть профиля работает, но его ретранслятор остановлен, проверь нужный адрес через `yapt --profile work proxy test IP:PORT` и восстанови ретранслятор через `yapt --profile work proxy recover IP:PORT`.

```bash
yapt profile stop personal
yapt profile remove personal
```

Удаление доступно для остановленного профиля. Остаются файлы пользователя и системная учётная запись ретранслятора без интерактивного входа. При повторном создании под тем же именем прежний домашний каталог снова будет доступен.

## Concurrent profiles

Use a running shared installation. Create, start and check each named tunnel as above. Place `--profile NAME` before `run`, `proxy`, `doctor`, `status`, `stats`, `preview` or `session`. Host launchers still use the default tunnel. Named status checks skip those launchers. Check them separately with `yapt list`. Unknown and inactive profiles reject launches.

A profile has its own SOCKS5 endpoint, network, loopback, processes, IPC, temporary files and persistent home. DNS and the optional CA are copied at creation. Default UDP follows the chosen endpoint. Use `--tcp-only` or `--udp-relay IP:PORT` for another UDP policy. All processes share a Linux user and can access that user's files, including other homes via absolute paths.

Names start with a lowercase letter and contain up to 16 lowercase letters or digits. The name `default` is reserved. Up to 63 slots may be allocated, subject to host resources and route conflicts. Use sudo through the CLI for management. Start profiles manually after reboot, update or global shutdown. Stopping the default network also stops all profiles. Removing a stopped profile keeps its private home and dedicated non-login relay account. Recreating a name reuses that home.

## Привязка профиля к проекту

В каталоге проекта выполни `yapt project bind work` для уже созданного профиля. В любой вложенной папке можно выполнить следующие команды.

```bash
yapt project show
yapt project run -- codex
yapt project run -- git status
yapt project list
```

Выбор действует только для `yapt project run`. Обычный `yapt run` и лаунчеры не меняются. Учитывается ближайший физический родительский каталог с привязкой, включая текущий. YAPT хранит сопоставления в `~/.local/share/yapt/projects.json` на хосте и игнорирует настройки репозитория. Профиль может быть остановлен во время привязки. Для запуска он должен работать.

Если привязки нет, каталог заменён или профиль удалён либо остановлен, команда завершается с ошибкой. После переноса каталога, повторного создания профиля или изменения идентификаторов файловой системы проверь и обнови привязку. Удалить точную запись можно через `yapt project unbind /путь/к/проекту`. Без аргумента удаляется запись текущего каталога. После удаления снова действует ближайшая родительская привязка, если она есть.

## Project selection

Bind an existing named profile to the current directory with `yapt project bind work`. Only `yapt project run -- COMMAND` uses this mapping. Run `yapt project show` to see the closest matching physical directory, or `yapt project list` to list all entries. The host user's private mapping file is outside the checkout. A missing, replaced or inactive selection never falls back to a different tunnel. Review and rebind after moving a checkout or recreating a profile. Use `yapt project unbind [DIRECTORY]` to remove an exact mapping. A parent binding may then apply.
