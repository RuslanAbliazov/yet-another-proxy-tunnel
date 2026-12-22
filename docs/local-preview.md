# Просмотр локального сервера из браузера

У приложения в `--shared` свой localhost. Если ты запустил сервер разработки в YAPT, открой второй терминал на хосте и выполни `yapt preview 8000`. Здесь 8000 — порт твоего сервера в сессии. Команда напечатает адрес вида `127.0.0.1:43217`. Для обычного HTTP открой этот адрес с префиксом `http://`. Оставь терминал открытым.

## Пример с тестовой страницей

В первом терминале запусти Python в новом каталоге, где будет только тестовая страница.

```bash
demo=$(mktemp -d "$HOME/yapt-demo-XXXXXXXX")
printf '%s\n' 'Hello from the shared session' > "$demo/index.html"
yapt run -- /usr/bin/python3 -m http.server 8000 --bind 127.0.0.1 --directory "$demo"
```

Во втором терминале запусти просмотр на 2 минуты. При желании можно указать свободный порт компьютера через `--listen`.

```bash
yapt preview 8000 --listen 18080 --seconds 120
```

Открой [тестовую страницу](http://127.0.0.1:18080/). Нажми Ctrl+C в каждом терминале для остановки просмотра и сервера. Если использован именованный профиль, укажи его перед обеими командами (`yapt --profile work run -- …` и `yapt --profile work preview 8000`).

## Ограничения

- Доступ предоставляется только по явной команде. Получить доступ к порту на компьютере могут **все локальные пользователи и процессы**, в том числе браузер. Используй только для своих тестовых серверов с безопасными данными. У программы нет отдельной проверки подлинности клиента. Не открывай так служебные интерфейсы, отладчики и страницы с секретами. Для входа в аккаунт используй инструкции из README.
- Обе стороны используют только IPv4 `127.0.0.1`. Клиент получает доступ к одному TCP-порту выбранного окружения. Адреса сети хоста изнутри не публикуются. Команда не разбирает HTTP и не записывает содержимое. Относительные ссылки работают, абсолютные URL и перенаправления сервер должен формировать сам.
- Время по умолчанию 300 секунд, предел 3600. После остановки сессии просмотр нужно открыть заново. Закрой просмотр до перезапуска сервера, поскольку порт в сессии может занять другая программа. До восьми одновременных подключений. Обмен без ответа от сервера закрывается через 60 секунд.
- Каждое подключение запускает отдельный процесс через обычный `yapt run`. Обычные проверки запуска остаются обязательными. Подходит для тестирования, расход ресурсов может быть заметен при загрузке большого сайта.

## Local development preview

Start a trusted development server on the isolated IPv4 loopback in a shared session. From a second host terminal run `yapt preview 8000` or `yapt --profile work preview 8000`. Use the printed loopback address with the protocol expected by your server. Choose a fixed host port with `--listen 18080`. The default lifetime is five minutes. Use `--seconds 120` to change it, up to one hour.

**All local users and processes can connect.** Use harmless test content only. No authentication is added. Close the preview before restarting the server because another process in the session could take over its port. Press Ctrl+C to close it early. Both sides are IPv4 loopback only, with up to eight concurrent TCP connections, one isolated launch per connection and a 60-second response idle timeout. HTTP, redirects and authentication are left to the application.
